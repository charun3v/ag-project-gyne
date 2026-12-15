import json
from pathlib import Path

from django.apps import apps
from django.core import serializers
from django.core.management.base import BaseCommand
from django.db import transaction


# Ordered by foreign-key dependency so parent tables precede child tables.
REFERENCE_MODELS = [
    ("core", "Role"),
    ("core", "State"),
    ("core", "District"),
    ("core", "Consultant"),
    ("core", "ComplianceReason"),
    ("core", "AppSetting"),
    ("clinical", "PrimarySite"),
    ("clinical", "Histology"),
    ("clinical", "Grade"),
    ("clinical", "StagingSystem"),
    ("clinical", "BasisOfDiagnosis"),
    ("clinical", "ECOGScore"),
    ("clinical", "EncounterType"),
    ("clinical", "SVGRegion"),
    ("investigations", "ImagingType"),
    ("investigations", "ImagingSite"),
    ("investigations", "PathSpecimen"),
    ("investigations", "PathBiopsySite"),
    ("investigations", "FNACSite"),
    ("investigations", "PathType"),
    ("investigations", "MolecularType"),
    ("investigations", "MolecularMarker"),
    ("investigations", "NodalStation"),
    ("investigations", "MRIOrganInvasionStatus"),
    ("radiotherapy", "EBRTIntent"),
    ("radiotherapy", "EBRTTechnique"),
    ("radiotherapy", "EBRTSite"),
    ("radiotherapy", "TreatmentCentre"),
    ("radiotherapy", "RTMachine"),
    ("radiotherapy", "InterruptionReason"),
    ("radiotherapy", "TreatmentCourseStatus"),
    ("radiotherapy", "BrachySourceType"),
    ("radiotherapy", "BrachyDosing"),
    ("radiotherapy", "ApplicatorType"),
    ("radiotherapy", "ApplicatorMeasurementDefinition"),
    ("radiotherapy", "ApplicatorFieldRule"),
    ("radiotherapy", "BrachyImageGuidance"),
    ("radiotherapy", "AnaesthesiaType"),
    ("radiotherapy", "BrachySessionStatus"),
    ("radiotherapy", "BrachyFractionStatus"),
    ("radiotherapy", "BrachyISTemplate"),
    ("systemic", "ChemoAgent"),
    ("systemic", "ChemoRegimen"),
    ("systemic", "ChemoRoute"),
    ("systemic", "DoseUnit"),
    ("systemic", "NACTStatus"),
    ("systemic", "ResponseStatus"),
    ("followup", "DiseaseStatus"),
    ("followup", "FollowUpContactType"),
    ("followup", "ProxyStatus"),
    ("followup", "RecurrenceSite"),
    ("followup", "CauseOfDeath"),
]

# Machine-local runtime settings that should stay out of versioned Git fixtures.
EXCLUDED_APP_SETTINGS = {
    "backup_destination_folder",
    "LastAutoUserDeactivationDate",
    "BackendPath",
}

DEFAULT_FIXTURE_PATH = (
    Path(__file__).resolve().parents[2] / "fixtures" / "reference_lookups.json"
)


def _find_existing_instance(model, pk_val, field_values):
    """Locate an existing row by primary key or unique field/tuple constraints."""
    pk_name = model._meta.pk.attname
    existing = model.objects.filter(**{pk_name: pk_val}).first()
    if existing is not None:
        return existing

    for field in model._meta.fields:
        if field.unique and not field.primary_key:
            val = field_values.get(field.attname)
            if val is not None:
                existing = model.objects.filter(**{field.attname: val}).first()
                if existing is not None:
                    return existing

    for unique_tuple in model._meta.unique_together:
        lookup = {}
        for fname in unique_tuple:
            fobj = model._meta.get_field(fname)
            lookup[fobj.attname] = field_values.get(fobj.attname)
        if all(v is not None for v in lookup.values()):
            existing = model.objects.filter(**lookup).first()
            if existing is not None:
                return existing

    return None


class Command(BaseCommand):
    help = (
        "Synchronize all reference lookup tables and RBAC roles between the "
        "database and the version-controlled JSON fixture."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--export",
            action="store_true",
            help="Export current database reference lookups and roles to the Git fixture.",
        )
        parser.add_argument(
            "--fixture",
            type=str,
            default=str(DEFAULT_FIXTURE_PATH),
            help="Path to the JSON fixture file.",
        )

    def handle(self, *args, **options):
        fixture_path = Path(options["fixture"])
        if options["export"]:
            self.export_lookups(fixture_path)
        else:
            self.import_lookups(fixture_path)

    def export_lookups(self, fixture_path: Path):
        fixture_path.parent.mkdir(parents=True, exist_ok=True)
        payload = []
        counts = {}

        for app_label, model_name in REFERENCE_MODELS:
            model = apps.get_model(app_label, model_name)
            qs = model.objects.all().order_by(model._meta.pk.name)
            if app_label == "core" and model_name == "AppSetting":
                qs = qs.exclude(setting_key__in=EXCLUDED_APP_SETTINGS)

            serialized = json.loads(serializers.serialize("json", qs))
            payload.extend(serialized)
            counts[f"{app_label}.{model_name}"] = len(serialized)

        with open(fixture_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")

        self.stdout.write(
            self.style.SUCCESS(
                f"Exported {len(payload)} reference lookup and role records across "
                f"{len(counts)} tables to {fixture_path}"
            )
        )

    @transaction.atomic
    def import_lookups(self, fixture_path: Path):
        if not fixture_path.exists():
            raise FileNotFoundError(f"Fixture not found: {fixture_path}")

        with open(fixture_path, "r", encoding="utf-8") as fh:
            records = json.load(fh)

        pk_map = {}
        created_count = 0
        updated_count = 0

        for entry in records:
            model_label = entry["model"]
            app_label, model_name = model_label.split(".")
            model = apps.get_model(app_label, model_name)
            fixture_pk = entry["pk"]
            raw_fields = entry["fields"]

            field_values = {}
            for field in model._meta.fields:
                if field.primary_key:
                    continue
                if field.is_relation:
                    if field.name in raw_fields:
                        fk_val = raw_fields[field.name]
                        rel_label = field.related_model._meta.label_lower
                        if fk_val is not None and rel_label in pk_map:
                            fk_val = pk_map[rel_label].get(fk_val, fk_val)
                        field_values[field.attname] = fk_val
                elif field.name in raw_fields:
                    field_values[field.attname] = raw_fields[field.name]

            existing = _find_existing_instance(model, fixture_pk, field_values)
            if existing is not None:
                changed = False
                for attr, val in field_values.items():
                    if getattr(existing, attr) != val:
                        setattr(existing, attr, val)
                        changed = True
                if changed:
                    existing.save()
                    updated_count += 1
                actual_pk = existing.pk
            else:
                create_kwargs = {model._meta.pk.attname: fixture_pk, **field_values}
                obj = model.objects.create(**create_kwargs)
                actual_pk = obj.pk
                created_count += 1

            pk_map.setdefault(model_label.lower(), {})[fixture_pk] = actual_pk

        self.stdout.write(
            self.style.SUCCESS(
                f"Synchronized {len(records)} reference lookup/role records "
                f"({created_count} created, {updated_count} updated) from {fixture_path}"
            )
        )
