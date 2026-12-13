import logging
from collections import Counter
from datetime import timedelta  # REVIEW: unused

from django.conf import settings  # REVIEW: unused
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.db.models import CharField, F, ProtectedError, Value

from .models import (
    Client, Batch,
    DeviceModelVersion, Device,
    DeviceRental, CompanyProfile, RemovalLog,
)

logger = logging.getLogger("warehouse.services")


# Exceptions
class RentalConflict(Exception):
    """A rental rule was broken (the view turns this into HTTP 409)."""


class DeviceNotFound(Exception):
    """The serial number doesn't match any device (the view turns this into HTTP 404)."""


class CompanyAlreadySet(Exception):
    """The company was already chosen and can't be changed."""


class CorrectionConflict(Exception):
    """A correction was refused because of a rule (the view turns this into HTTP 409)."""


class RemovalConflict(Exception):
    """A removal was refused because something still references the record, or a rule forbids it
    (the view turns this into HTTP 409)."""


# Clients, models, versions and batches
class ClientService:

    # -------------------------------------------------------------------------
    # Internal helpers
    # -------------------------------------------------------------------------

    @staticmethod
    def _resolve_model_version(model, version):
        """
        Return the version record for (model, version): the existing one if there is one,
        a new one only the first time it is needed. Returns (model_version, created).
        """
        model_version, created = DeviceModelVersion.objects.get_or_create(model=model, version=version)
        logger.info(
            f"_resolve_model_version | model={model} version={model_version.version} created={created}"
        )
        return model_version, created

    @staticmethod
    def _create_batch(client, batch_code, model_version):
        """
        Create a batch for the client and product. A client can have several batches for the
        same model and version (repeat orders); each needs its own unique batch code.
        """
        if BatchCodeService._overlaps_other_batch(batch_code):
            raise ValueError(f"Batch code '{batch_code}' overlaps an existing batch code.")

        try:
            # savepoint, so a duplicate does not poison the surrounding transaction
            with transaction.atomic():
                batch = Batch.objects.create(client=client, batch_code=batch_code, model_version=model_version)
        except IntegrityError:
            logger.warning(f"_create_batch | batch code already exists | batch_code={batch_code}")
            raise ValueError(f"Batch code '{batch_code}' already exists.")

        logger.info(f"_create_batch | created batch_id={batch.id} batch_code={batch.batch_code}")
        return batch

    # -------------------------------------------------------------------------
    # Add Clients: base step and linking step
    # -------------------------------------------------------------------------

    @staticmethod
    @transaction.atomic
    def create_bulk_base(clients_data):
        logger.info(f"create_bulk_base | starting | count={len(clients_data)}")
        created = []

        for entry in clients_data:
            try:
                client = Client.objects.create(client_name=entry["client_name"])
            except IntegrityError:
                logger.warning(f"create_bulk_base | client already exists | client_name={entry['client_name']}")
                raise ValueError(f"Client '{entry['client_name']}' already exists.")

            created.append(client)
            logger.info(f"create_bulk_base | created client={client.client_name}")

        logger.info(f"create_bulk_base | success | total_created={len(created)}")
        return created

    @staticmethod
    @transaction.atomic
    def create_bulk_links(links_data):

        logger.info(f"create_bulk_links | starting | count={len(links_data)}")
        created = []

        for entry in links_data:

            # Linking is only for a client's first batch.
            # Any further batch must go through Existing Client.
            if Batch.objects.filter(client=entry["client"]).exists():
                logger.warning(f"create_bulk_links | client already has a batch | client={entry['client']}")
                raise ValueError(
                    f"Client '{entry['client'].client_name}' already has a batch code. "
                    "Use Existing Client to add more."
                )

            model_version, _ = ClientService._resolve_model_version(entry["model"], entry["version"])
            batch = ClientService._create_batch(entry["client"], entry["batch_code"], model_version)

            created.append({"batch": batch, "model_version": model_version})
            logger.info(f"create_bulk_links | created batch={batch.batch_code} version={model_version.version}")

        logger.info(f"create_bulk_links | success | total_created={len(created)}")
        return created

    # -------------------------------------------------------------------------
    # Existing Client
    # -------------------------------------------------------------------------

    @staticmethod
    @transaction.atomic
    def create_existing_client_batch(client_id, model, version, batch_code):
        """Existing client, any model and version, new batch code. The product is reused if it exists."""
        logger.info(f"create_existing_client_batch | client_id={client_id} model={model} version={version} batch_code={batch_code}")
        try:
            client = Client.objects.get(id=client_id)
        except Client.DoesNotExist:
            logger.warning(f"create_existing_client_batch | client not found | client_id={client_id}")
            raise ValueError(f"Client with id '{client_id}' does not exist.")

        model_version, _ = ClientService._resolve_model_version(model, version)
        batch = ClientService._create_batch(client, batch_code, model_version)

        logger.info(f"create_existing_client_batch | success | batch_id={batch.id} version_id={model_version.id}")
        return batch

    @staticmethod
    def get_client_batches_for_version(client_id, version_id):
        """
        The batches a client already has for a product (model and version), oldest first.
        An empty list means the client has not bought this product yet.
        """
        logger.info(f"get_client_batches_for_version | client_id={client_id} version_id={version_id}")

        if not Client.objects.filter(id=client_id).exists():
            logger.warning(f"get_client_batches_for_version | client not found | client_id={client_id}")
            raise ValueError(f"Client with id '{client_id}' does not exist.")

        if not DeviceModelVersion.objects.filter(id=version_id).exists():
            logger.warning(f"get_client_batches_for_version | version not found | version_id={version_id}")
            raise ValueError("Selected model and version do not exist.")

        return list(
            Batch.objects.filter(client_id=client_id, model_version_id=version_id)
            .order_by('id')
            .values('id', 'batch_code')
        )

    # -------------------------------------------------------------------------
    # Lookups (dropdowns and lists)
    # -------------------------------------------------------------------------

    @staticmethod
    def get_clients_names():
        logger.info("get_clients_names | fetching all clients")
        return Client.objects.values('id', 'client_name').order_by('client_name')

    @staticmethod
    def get_clients_awaiting_linking():
        logger.info("get_clients_awaiting_linking | fetching clients without a batch")
        return (
            Client.objects.filter(batches__isnull=True)
            .values('id', 'client_name')
            .order_by('client_name')
        )

    @staticmethod
    def get_device_models():
        logger.info("get_device_models | fetching distinct model names")
        return DeviceModelVersion.objects.values('model').distinct().order_by('model')

    @staticmethod
    def get_device_model_versions(model):
        logger.info(f"get_device_model_versions | model={model}")
        return (
            DeviceModelVersion.objects.filter(model=model)
            .values('id', 'version')
            .order_by('version')
        )

    # -------------------------------------------------------------------------
    # Reference corrections (client, model, version)
    # -------------------------------------------------------------------------

    @staticmethod
    def correct_reference(model_class, instance_id, new_data, user):
        try:
            with transaction.atomic():
                instance = model_class.objects.select_for_update().get(id=instance_id)

                for field, value in new_data.items():
                    setattr(instance, field, value)

                instance.correction_count += 1
                instance.last_corrected_by = user
                instance.last_corrected_at = timezone.now()
                instance.save(update_fields=list(new_data.keys()) + ['correction_count', 'last_corrected_by', 'last_corrected_at'])

                logger.info(f"correct_reference | {model_class.__name__} | id={instance_id} | by={user}")
                return instance
        except IntegrityError:
            logger.warning(f"correct_reference | duplicate | {model_class.__name__} | id={instance_id} | new_data={new_data}")
            raise ValueError("That value already exists.")

    @staticmethod
    def rename_model(old_name, new_name, user):
        """Rename a model: every (model, version) row of that model takes the new name."""
        try:
            with transaction.atomic():
                rows = list(DeviceModelVersion.objects.select_for_update().filter(model=old_name))
                if not rows:
                    raise DeviceModelVersion.DoesNotExist
                    logger.warning(f"rename_model | model not found | old_name={old_name}")
                if DeviceModelVersion.objects.filter(model=new_name).exists():
                    logger.warning(f"rename_model | name already exists | {old_name} -> {new_name}")
                    raise ValueError(f"A model named '{new_name}' already exists.")

                now = timezone.now()
                for row in rows:
                    row.model = new_name
                    row.correction_count += 1
                    row.last_corrected_by = user
                    row.last_corrected_at = now
                DeviceModelVersion.objects.bulk_update(
                    rows, ['model', 'correction_count', 'last_corrected_by', 'last_corrected_at']
                )
                logger.info(f"rename_model | {old_name} -> {new_name} | rows={len(rows)} | by={user}")
        except IntegrityError:
            logger.warning(f"rename_model | duplicate | {old_name} -> {new_name}")
            raise ValueError("That model name already exists.")

    # -------------------------------------------------------------------------
    # Single-record helpers (kept for existing callers)
    # -------------------------------------------------------------------------

    @staticmethod
    def create_device_model(model):
        # REVIEW: _create_model does not exist on this class, so this raises AttributeError if called
        return ClientService._create_model(model)

    @staticmethod
    def create_client_batchcode(client, batch_code, model_version):
        return ClientService._create_batch(client, batch_code, model_version)

    @staticmethod
    def create_model_version(model, version):
        model_version, _ = ClientService._resolve_model_version(model, version)
        return model_version


# Devices: scanning and confirming
class DeviceService:

    # Scanning
    @staticmethod
    def scan_device(serial_number):
        serial_number = serial_number
        logger.info(f"scan_device | serial_number={serial_number}")

        # Batches whose code is exactly the start of the SN (2 is enough to detect ambiguity)
        candidates = list(
            Batch.objects
            .select_related('client', 'model_version')
            .exclude(batch_code='')
            .annotate(sn=Value(serial_number, output_field=CharField()))
            .filter(sn__startswith=F('batch_code'))[:2]
        )

        if not candidates:
            logger.warning(f"scan_device | no batch match | serial_number={serial_number}")
            raise ValueError(f"No batch matches serial number '{serial_number}'.")

        if len(candidates) > 1:
            logger.warning(f"scan_device | ambiguous batch match | serial_number={serial_number}")
            raise ValueError(
                f"Serial number '{serial_number}' matches more than one batch code. "
                "Resolve the batch codes before scanning."
            )

        batch = candidates[0]

        try:
            # savepoint
            with transaction.atomic():
                Device.objects.create(
                    serial_number=serial_number,
                    batch=batch,
                    device_status='ACTIVE',
                )
        except IntegrityError:
            logger.warning(f"scan_device | serial number already exists | serial_number={serial_number}")
            raise ValueError(f"Device '{serial_number}' already exists.")

        logger.info(f"scan_device | success | serial_number={serial_number} batch_code={batch.batch_code}")


    @staticmethod
    def find_device(serial_number):
        """Look a device up by serial number, for the removal screen. Raises Device.DoesNotExist."""
        device = (
            Device.objects.select_related('batch__client', 'batch__model_version')
            .get(serial_number=serial_number)
        )
        return {
            "id": device.id,
            "serial_number": device.serial_number,
            "batch_code": device.batch.batch_code,
            "client_name": device.batch.client.client_name,
            "model": device.batch.model_version.model,
            "version": device.batch.model_version.version,
            "device_status": device.device_status,
        }


# Batch code lookup and correction
class BatchCodeService:
    """Looking up and correcting a batch's code."""

    @staticmethod
    def _is_in_use(batch):
        """
        True once a device or a scan exists under the batch. A serial number carries its batch
        code, so a code that real serial numbers already use was not a typo.
        """
        return (
            Device.objects.filter(batch=batch).exists()
        )

    @staticmethod
    def _overlaps_other_batch(code, exclude_id=None):
        """
        True if another batch code starts with `code`, or `code` starts with another batch code.
        An identical code is not an overlap here: the unique constraint reports it as "already exists".
        """
        others = Batch.objects.exclude(pk=exclude_id).exclude(batch_code=code)
        return (
            others.filter(batch_code__startswith=code).exists()
            or others.annotate(c=Value(code, output_field=CharField()))
                     .filter(c__startswith=F('batch_code')).exists()
        )

    @staticmethod
    def find_batch(batch_code):
        """Look a batch up by its code, for the correction screen. Raises Batch.DoesNotExist."""
        batch = Batch.objects.select_related('client', 'model_version').get(batch_code=batch_code)
        return {
            "id": batch.id,
            "batch_code": batch.batch_code,
            "client_name": batch.client.client_name,
            "model": batch.model_version.model,
            "version": batch.model_version.version,
            "correctable": not BatchCodeService._is_in_use(batch),
        }

    @staticmethod
    def correct_batch_code(batch_id, new_code, user):
        """Fix a mistyped batch code, only while nothing has been scanned or registered under it."""
        try:
            with transaction.atomic():
                batch = Batch.objects.select_for_update().get(id=batch_id)
                old_code = batch.batch_code

                if new_code == old_code:
                    raise CorrectionConflict("The new batch code is the same as the current one.")

                if Device.objects.filter(batch=batch).exclude(serial_number__startswith=new_code).exists():
                    raise CorrectionConflict("The new code doesn't match the serial numbers already scanned under this batch.")
                if BatchCodeService._overlaps_other_batch(new_code, exclude_id=batch.pk):
                    raise CorrectionConflict("The new batch code overlaps an existing batch code.")

                batch.batch_code = new_code
                batch.correction_count += 1
                batch.corrected_at = timezone.now()
                batch.save(update_fields=['batch_code', 'correction_count', 'corrected_at'])

                logger.info(f"correct_batch_code | batch_id={batch_id} | {old_code} -> {new_code} | by={user}")
                return batch
        except IntegrityError:
            logger.warning(f"correct_batch_code | duplicate | batch_id={batch_id} | new_code={new_code}")
            raise CorrectionConflict(f"Batch code '{new_code}' already exists.")


# Removal: only for records created by mistake
class RemovalService:
    """
    Remove a record that was created by mistake, and everything below it, in one action.

    Removing a client removes its batches and their devices; removing a batch removes its devices.
    The removal is refused as a whole when anything in that tree has history: a rental, a device
    that is not ACTIVE, the servicing company. The PROTECT foreign keys are the last guard, so a
    department that later references a device also blocks the removal without any change here.
    Every removed record gets its own RemovalLog line, written in the same transaction.

    preview() runs the same removal and rolls it back, so it says exactly what would happen.
    Raises the model's DoesNotExist for an unknown id (the view turns this into HTTP 404).
    """

    _NAMES = {
        Batch: ("batch", "batches"),
        Device: ("device", "devices"),
        DeviceRental: ("rental", "rentals"),
        CompanyProfile: ("company setting", "company settings"),
    }

    # -------------------------------------------------------------------------
    # Internal helpers
    # -------------------------------------------------------------------------

    @staticmethod
    def _count(number, singular, plural=None):
        return f"{number} {singular if number == 1 else (plural or singular + 's')}"

    @staticmethod
    def _describe_blockers(error):
        """What a ProtectedError says still references the record, e.g. '3 devices, 1 rental'."""
        counts = Counter(type(obj) for obj in error.protected_objects)
        parts = []
        for model_class, number in counts.items():
            fallback = (model_class._meta.verbose_name, model_class._meta.verbose_name_plural)
            singular, plural = RemovalService._NAMES.get(model_class, fallback)
            parts.append(f"{number} {singular if number == 1 else plural}")
        return ", ".join(sorted(parts))

    @staticmethod
    def _plan(record_type, record_id):
        """Lock everything the removal would touch, and list what blocks it."""
        Type = RemovalLog.RecordType
        count = RemovalService._count
        plan = {"client": None, "version": None, "batches": [], "devices": [], "blockers": []}

        if record_type == Type.CLIENT:
            client = Client.objects.select_for_update().get(id=record_id)
            plan["client"] = client
            if CompanyProfile.objects.filter(client=client).exists():
                plan["blockers"].append("it is the servicing company")
            rentals = DeviceRental.objects.filter(rental_client=client).count()
            if rentals:
                plan["blockers"].append(f"{count(rentals, 'rental')} made out to it")
            plan["batches"] = list(
                Batch.objects.select_for_update(of=("self",))
                .select_related("client", "model_version")
                .filter(client=client).order_by("pk")
            )

        elif record_type == Type.BATCH:
            plan["batches"] = [
                Batch.objects.select_for_update(of=("self",))
                .select_related("client", "model_version")
                .get(id=record_id)
            ]

        elif record_type == Type.DEVICE:
            device = (
                Device.objects.select_for_update(of=("self",))
                .select_related("batch").get(id=record_id)
            )
            plan["devices"] = [device]
            if device.device_status != "ACTIVE":
                plan["blockers"].append(f"it is {device.device_status.lower()} and kept as history")
            if DeviceRental.objects.filter(device=device).exists():
                plan["blockers"].append("it has rental history")

        elif record_type == Type.MODEL_VERSION:
            version = DeviceModelVersion.objects.select_for_update().get(id=record_id)
            plan["version"] = version
            batches = Batch.objects.filter(model_version=version).count()
            if batches:
                plan["blockers"].append(f"it is used by {count(batches, 'batch', 'batches')}")

        # A client or batch takes its devices with it, if every one of them can go.
        if record_type in (Type.CLIENT, Type.BATCH):
            devices = list(
                Device.objects.select_for_update(of=("self",))
                .select_related("batch")
                .filter(batch__in=plan["batches"]).order_by("pk")
            )
            plan["devices"] = devices
            kept = sum(1 for device in devices if device.device_status != "ACTIVE")
            if kept:
                plan["blockers"].append(f"{count(kept, 'device')} scrapped or decommissioned")
            rented = DeviceRental.objects.filter(device__in=devices).values("device").distinct().count()
            if rented:
                plan["blockers"].append(f"{count(rented, 'device')} with rental history")

        return plan

    @staticmethod
    def _summary(plan):
        return {
            "records": {
                "clients": 1 if plan["client"] is not None else 0,
                "batches": len(plan["batches"]),
                "devices": len(plan["devices"]),
                "model_versions": 1 if plan["version"] is not None else 0,
            },
            "blockers": list(plan["blockers"]),
            "can_remove": not plan["blockers"],
        }

    @staticmethod
    def _log_rows(plan):
        """One unsaved RemovalLog row per record, built before the rows are deleted."""
        Type = RemovalLog.RecordType
        rows = []
        for device in plan["devices"]:
            rows.append(RemovalLog(
                record_type=Type.DEVICE, record_id=device.pk,
                record_label=device.serial_number[:255], details=f"batch={device.batch.batch_code}"[:500],
            ))
        for batch in plan["batches"]:
            product = batch.model_version
            rows.append(RemovalLog(
                record_type=Type.BATCH, record_id=batch.pk, record_label=batch.batch_code[:255],
                details=f"client={batch.client.client_name}; product={product.model} {product.version}"[:500],
            ))
        if plan["client"] is not None:
            rows.append(RemovalLog(
                record_type=Type.CLIENT, record_id=plan["client"].pk,
                record_label=plan["client"].client_name[:255],
            ))
        if plan["version"] is not None:
            rows.append(RemovalLog(
                record_type=Type.MODEL_VERSION, record_id=plan["version"].pk,
                record_label=f"{plan['version'].model} {plan['version'].version}"[:255],
            ))
        return rows

    @staticmethod
    def _run(record_type, record_id, reason, user, dry_run):
        noun = RemovalLog.RecordType(record_type).label.lower()
        summary = None
        try:
            with transaction.atomic():
                plan = RemovalService._plan(record_type, record_id)
                summary = RemovalService._summary(plan)

                if plan["blockers"]:
                    if dry_run:
                        return summary
                    logger.warning(f"remove | {record_type} | refused | id={record_id} | {plan['blockers']}")
                    raise RemovalConflict(f"This {noun} can't be removed: {'; '.join(plan['blockers'])}.")

                rows = RemovalService._log_rows(plan)

                # From the end of the chain backwards: devices, batches, then the client or product.
                Device.objects.filter(pk__in=[device.pk for device in plan["devices"]]).delete()
                Batch.objects.filter(pk__in=[batch.pk for batch in plan["batches"]]).delete()
                if plan["client"] is not None:
                    plan["client"].delete()
                if plan["version"] is not None:
                    plan["version"].delete()

                if dry_run:
                    transaction.set_rollback(True)
                else:
                    for row in rows:
                        row.reason = reason
                        row.removed_by = user
                    RemovalLog.objects.bulk_create(rows)

        except ProtectedError as error:
            blockers = RemovalService._describe_blockers(error)
            logger.warning(f"remove | {record_type} | protected | id={record_id} | blockers={blockers}")
            if dry_run:
                summary["blockers"] = [f"it is still used by {blockers}"]
                summary["can_remove"] = False
                return summary
            raise RemovalConflict(f"This {noun} can't be removed: it is still used by {blockers}.")
        except IntegrityError:
            # something started referencing the record while it was being removed
            logger.warning(f"remove | {record_type} | integrity error | id={record_id}")
            raise RemovalConflict(f"This {noun} changed while it was being removed. Try again.")

        if not dry_run:
            logger.info(f"remove | {record_type} | id={record_id} | {summary['records']} | by={user}")
        return summary

    # -------------------------------------------------------------------------
    # Public
    # -------------------------------------------------------------------------

    @staticmethod
    def preview(record_type, record_id):
        """
        What removing this record would do, without doing it. Returns
        {"records": {clients, batches, devices, model_versions}, "blockers": [...], "can_remove": bool}.
        """
        return RemovalService._run(record_type, record_id, reason=None, user=None, dry_run=True)

    @staticmethod
    def remove(record_type, record_id, reason, user):
        """
        Remove the record and everything below it, or refuse as a whole with RemovalConflict.
        Returns the same summary as preview(), for the record counts.
        """
        return RemovalService._run(record_type, record_id, reason=reason, user=user, dry_run=False)


# Company (the servicing company, set once)
class CompanyService:

    @staticmethod
    def get_company_client_or_none():
        profile = CompanyProfile.objects.select_related("client").first()
        return profile.client if profile else None

    @classmethod
    def get_company_client(cls):
        client = cls.get_company_client_or_none()
        if client is None:
            logger.warning("get_company_client | company not set up yet")
            raise RentalConflict("The servicing company has not been set up yet.")
        return client

    @classmethod
    def set_company(cls, *, client, user):
        """One-time. The unique constraints make a second call fail even in a race."""

        logger.info(f"set_company | client_id={client.pk} | by={user}")
        try:
            with transaction.atomic():
                return CompanyProfile.objects.create(client=client, set_by=user)
        except IntegrityError:
            logger.warning(f"set_company | already set | attempted_client_id={client.pk} | by={user}")
            raise CompanyAlreadySet("The company has already been set and can't be changed.")
            # REVIEW: the line below is unreachable (it follows a raise) and has a typo ("compnay")
            raise RentalConflict("The servicing compnay has not been set up yet.")


# Rentals
class DeviceRentalService:

    # -------------------------------------------------------------------------
    # Ownership
    # -------------------------------------------------------------------------

    @staticmethod
    def is_company_owned(device, company=None):
        """
        A device is company-owned when its Batch belongs to the company's own
        Client row (Device -> Batch -> Client). Reads the CURRENT batch, so if
        a batch is ever reassigned to another client the device stops being
        rentable automatically. Kept in one place so the definition of
        "company-owned" can change without touching callers.
        """
        if company is None:
            company = CompanyService.get_company_client()
        return device.batch.client_id == company.pk

    # Find the active rental for a device, if any. Raises DeviceNotFound if the serial number is not a device.
    @staticmethod
    def find_active_rental(serial_number):
        """
        Scan on End Rental. Raises DeviceNotFound for a serial number that is not a device;
        returns None for a device that exists but is not on rent.
        """
        sn = serial_number.strip()
        if not Device.objects.filter(serial_number=sn).exists():
            raise DeviceNotFound(f"Device '{sn}' was not found.")
        return DeviceRentalService.get_active_rental(sn)

    # -------------------------------------------------------------------------
    # Assigning rentals
    # -------------------------------------------------------------------------

    @staticmethod
    def _assert_rentable(device, company, rental_client=None):
        """One rule set, used at scan time (check_rentable) and at submit time (create_rentals)."""
        if not DeviceRentalService.is_company_owned(device, company):
            logger.warning(f"_assert_rentable | not company-owned | serial_number={device.serial_number}")
            raise RentalConflict(
                f"Device '{device.serial_number}' is not company-owned and cannot be rented."
            )
        if rental_client is not None and rental_client.pk == company.pk:
            logger.warning(f"_assert_rentable | rental client is the owner | serial_number={device.serial_number}")
            raise RentalConflict("A device cannot be rented to the company that owns it.")
        if device.device_status != "ACTIVE":
            logger.warning(f"_assert_rentable | device not active | serial_number={device.serial_number} status={device.device_status}")
            raise RentalConflict(
                f"Device '{device.serial_number}' is not available for rental."
            )
        if DeviceRental.objects.filter(device=device, returned_at__isnull=True).exists():
            logger.warning(f"_assert_rentable | already rented | serial_number={device.serial_number}")
            raise RentalConflict(
                f"Device '{device.serial_number}' is already rented out."
            )

    @staticmethod
    def check_rentable(serial_number):
        """Read-only scan-time check. create_rentals re-checks everything under lock."""
        sn = serial_number.strip()
        device = Device.objects.select_related("batch").filter(serial_number=sn).first()
        if device is None:
            raise DeviceNotFound(f"Device '{sn}' was not found.")
        company = CompanyService.get_company_client()  # 409 if not set up yet
        DeviceRentalService._assert_rentable(device, company)
        return device

    @staticmethod
    def create_rentals(items):
        """
        items: list of validated dicts {device, rental_client, expected_return_date}
        All-or-nothing. Rejects the same device appearing twice in one request.
        """
        device_ids = [i["device"].pk for i in items]
        if len(device_ids) != len(set(device_ids)):
            logger.warning(f"create_rentals | duplicate devices | device_ids={device_ids}")
            raise RentalConflict("The same device appears more than once in this request.")

        company = CompanyService.get_company_client()  # 409 if not set up yet

        created = []
        with transaction.atomic():
            # Lock the device rows in a stable order to avoid deadlocks.
            # of=("self",) locks only the Device rows, not the joined Batch.
            locked = {
                d.pk: d
                for d in Device.objects.select_related("batch")
                .select_for_update(of=("self",))
                .filter(pk__in=device_ids)
                .order_by("pk")
            }
            for item in items:
                device = locked[item["device"].pk]
                DeviceRentalService._assert_rentable(
                    device, company, rental_client=item["rental_client"]
                )
                created.append(
                    DeviceRental.objects.create(
                        device=device,
                        rental_client=item["rental_client"],
                        expected_return_date=item["expected_return_date"],
                    )
                )
            logger.info(f"create_rentals | success | count={len(created)} rental_ids={[r.pk for r in created]}")
        return created

    # -------------------------------------------------------------------------
    # Looking up and ending rentals
    # -------------------------------------------------------------------------

    @staticmethod
    def get_active_rental(serial_number):
        return (
            DeviceRental.objects.select_related("device", "rental_client")
            .filter(device__serial_number=serial_number.strip(), returned_at__isnull=True)
            .first()
        )

    @staticmethod
    def _assert_can_end(rental, end_date):
        """The end-date rules, shared by end_rental and end_rentals."""
        if rental.returned_at is not None:
            logger.warning(f"_assert_can_end | rental already ended | rental_id={rental.pk}")
            raise RentalConflict("This rental has already been ended.")
        if end_date < timezone.localtime(rental.start_date).date():
            logger.warning(f"_assert_can_end | end date is before rental start date | date={end_date}" )
            raise RentalConflict("End date cannot be before the rental start date.")
        if end_date > timezone.localdate():
            logger.warning(f"_assert_can_end | end date is in the future | date={end_date}" )
            raise RentalConflict("End date cannot be in the future.")
        # TODO when Repairs/Production exist: a rental can never end while the
        # device is on a processing line. Refuse here.


    @staticmethod
    def end_rentals(rental_ids, end_date):
        """Close one or many rentals with one shared end date. All-or-nothing."""
        ids = list(rental_ids)
        if len(ids) != len(set(ids)):
            raise RentalConflict("The same rental appears more than once in this request.")

        with transaction.atomic():
            # Lock the rental rows in a stable order to avoid deadlocks.
            locked = {
                r.pk: r
                for r in DeviceRental.objects.select_related("device", "rental_client")
                .select_for_update(of=("self",))
                .filter(pk__in=ids)
                .order_by("pk")
            }

            ended = []
            for rental_id in ids:
                rental = locked.get(rental_id)
                if rental is None:
                    raise RentalConflict(f"Rental {rental_id} does not exist.")
                try:
                    DeviceRentalService._assert_can_end(rental, end_date)
                except RentalConflict as e:
                    # name the device so the agent knows which one blocked the batch
                    raise RentalConflict(f"{rental.device.serial_number}: {e}") from e
                rental.returned_at = end_date
                ended.append(rental)

            DeviceRental.objects.bulk_update(ended, ["returned_at"])
            logger.info(f"end_rentals | success | count={len(ended)} end_date={end_date}")
        return ended



    # Operational client (used by Repairs, Production)
   
    @staticmethod
    def resolve_operational_client(serial_number):
        """
        Rental-first resolution, per the functional design:
        Device must exist -> active rental client -> else Batch client.
        Returns (client, source) where source is "RENTAL" or "BATCH".
        """
        try:
            device = Device.objects.select_related("batch__client").get(
                serial_number=serial_number
            )
        except Device.DoesNotExist:
            raise DeviceNotFound(f"Serial number '{serial_number}' is not a valid device.")

        rental = (
            DeviceRental.objects.select_related("rental_client")
            .filter(device=device, returned_at__isnull=True)
            .first()
        )
        if rental:
            return rental.rental_client, "RENTAL"
        return device.batch.client, "BATCH"