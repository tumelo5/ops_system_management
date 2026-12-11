"""
Removal (Correct Info > Remove entry), tested one layer at a time.

  Model      : the PROTECT foreign keys that make a careless delete impossible   (TestCase)
  Serializer : the reason is required, trimmed and capped                        (SimpleTestCase, no DB)
  Service    : preview and remove, the blockers, the log, all-or-nothing         (TestCase)
  API        : permissions, status codes, response shape                         (APITestCase)

A client is removed with its batches and their devices; a batch with its devices. The whole
removal is refused when anything in that tree has history (a rental, a scrapped or
decommissioned device, the servicing company). Each rule is tested where it lives (service);
the API tests only prove it comes back as the right status.
"""
from unittest import mock

from django.db.models import PROTECT, ProtectedError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from rest_framework import status

from ..models import (
    Batch, Client, CompanyProfile, Device, DeviceModelVersion, DeviceRental, RemovalLog,
)
from ..serializers import RemovalSerializer
from ..services import RemovalConflict, RemovalService
from .base import WarehouseAPITestCase
from .factories import OTHER_DEPARTMENT, make_batch, make_client, make_model_version, make_user

T = RemovalLog.RecordType


def make_tree(client_name, codes, per_batch=2):
    """A client with one batch per code; each batch holds per_batch devices (code + two digits)."""
    client = make_client(client_name)
    product = make_model_version(model=f"model-{client_name}", version="v1")
    batches = []
    for code in codes:
        batch = Batch.objects.create(client=client, batch_code=code, model_version=product)
        for number in range(per_batch):
            Device.objects.create(serial_number=f"{code}{number:02d}", batch=batch)
        batches.append(batch)
    return client, product, batches


def counts():
    return {
        "clients": Client.objects.count(),
        "batches": Batch.objects.count(),
        "devices": Device.objects.count(),
        "versions": DeviceModelVersion.objects.count(),
        "rentals": DeviceRental.objects.count(),
        "logs": RemovalLog.objects.count(),
    }


# Model layer
class ProtectedForeignKeyTests(TestCase):

    def test_every_foreign_key_pointing_at_the_warehouse_chain_is_protect(self):
        # A department added later that points at a Device, Batch, Client or product with CASCADE
        # would let a removal silently take its data too. This test fails first, on purpose.
        for model in (Client, DeviceModelVersion, Batch, Device):
            for relation in model._meta.related_objects:
                name = f"{relation.related_model.__name__}.{relation.field.name} -> {model.__name__}"
                with self.subTest(name):
                    self.assertIs(relation.on_delete, PROTECT)

    def test_a_client_with_a_batch_cannot_be_deleted(self):
        batch = make_batch(batch_code="abc")
        with self.assertRaises(ProtectedError):
            batch.client.delete()

    def test_a_product_used_by_a_batch_cannot_be_deleted(self):
        batch = make_batch(batch_code="abc")
        with self.assertRaises(ProtectedError):
            batch.model_version.delete()

    def test_a_batch_with_a_device_cannot_be_deleted(self):
        batch = make_batch(batch_code="abc")
        Device.objects.create(serial_number="abc001", batch=batch)
        with self.assertRaises(ProtectedError):
            batch.delete()

    def test_a_device_with_a_rental_cannot_be_deleted(self):
        batch = make_batch(batch_code="abc")
        device = Device.objects.create(serial_number="abc001", batch=batch)
        DeviceRental.objects.create(device=device, rental_client=make_client("renter"))
        with self.assertRaises(ProtectedError):
            device.delete()


# Serializer layer
class RemovalSerializerTests(SimpleTestCase):

    def errors_for(self, data):
        serializer = RemovalSerializer(data=data)
        self.assertFalse(serializer.is_valid())
        return [str(e) for e in serializer.errors["reason"]]

    def test_reason_is_trimmed_but_not_lowercased(self):
        serializer = RemovalSerializer(data={"reason": "  Created by Mistake  "})
        self.assertTrue(serializer.is_valid())
        self.assertEqual(serializer.validated_data["reason"], "Created by Mistake")

    def test_reason_of_exactly_255_characters_is_accepted(self):
        self.assertTrue(RemovalSerializer(data={"reason": "a" * 255}).is_valid())

    def test_reason_over_255_characters_is_rejected(self):
        self.assertEqual(
            self.errors_for({"reason": "a" * 256}),
            ["The reason must be 255 characters or fewer."],
        )

    def test_missing_null_empty_and_whitespace_reasons_are_rejected(self):
        for data in ({}, {"reason": None}, {"reason": ""}, {"reason": "   "}):
            with self.subTest(data=data):
                self.assertEqual(self.errors_for(data), ["A reason is required."])


# Service layer
class RemovalServiceTestCase(TestCase):

    def setUp(self):
        self.user = make_user(department="warehouse")


class RemovalPreviewServiceTests(RemovalServiceTestCase):

    def test_preview_counts_the_whole_tree_and_removes_nothing(self):
        client, product, _ = make_tree("acme", ["aa1", "bb2"])
        before = counts()

        preview = RemovalService.preview(T.CLIENT, client.id)

        self.assertEqual(preview["records"], {"clients": 1, "batches": 2, "devices": 4, "model_versions": 0})
        self.assertEqual(preview["blockers"], [])
        self.assertTrue(preview["can_remove"])
        self.assertEqual(counts(), before)

    def test_preview_of_a_blocked_removal_lists_the_blockers_and_changes_nothing(self):
        client, _, _ = make_tree("acme", ["aa1"])
        DeviceRental.objects.create(device=Device.objects.get(serial_number="aa100"), rental_client=make_client("renter"))
        before = counts()

        preview = RemovalService.preview(T.CLIENT, client.id)

        self.assertFalse(preview["can_remove"])
        self.assertEqual(preview["blockers"], ["1 device with rental history"])
        self.assertEqual(counts(), before)

    def test_preview_of_an_unknown_id_raises_does_not_exist(self):
        for record_type, model in (
            (T.CLIENT, Client), (T.BATCH, Batch), (T.DEVICE, Device), (T.MODEL_VERSION, DeviceModelVersion),
        ):
            with self.subTest(record_type=record_type):
                with self.assertRaises(model.DoesNotExist):
                    RemovalService.preview(record_type, 999999)


class RemovalServiceTests(RemovalServiceTestCase):

    # --- what gets removed ---

    def test_removing_a_client_takes_its_batches_and_devices_and_keeps_the_product(self):
        client, product, _ = make_tree("acme", ["aa1", "bb2"])
        other, _, _ = make_tree("other", ["cc3"])

        summary = RemovalService.remove(T.CLIENT, client.id, "Created by mistake", self.user)

        self.assertEqual(summary["records"], {"clients": 1, "batches": 2, "devices": 4, "model_versions": 0})
        self.assertFalse(Client.objects.filter(id=client.id).exists())
        self.assertFalse(Batch.objects.filter(batch_code__in=["aa1", "bb2"]).exists())
        self.assertFalse(Device.objects.filter(serial_number__startswith="aa1").exists())
        self.assertTrue(DeviceModelVersion.objects.filter(id=product.id).exists())
        # another client's data is untouched
        self.assertTrue(Client.objects.filter(id=other.id).exists())
        self.assertEqual(Device.objects.filter(batch__client=other).count(), 2)

    def test_removing_a_batch_takes_its_devices_and_keeps_the_client_and_product(self):
        client, product, (first, second) = make_tree("acme", ["aa1", "bb2"])

        summary = RemovalService.remove(T.BATCH, first.id, "Wrong batch", self.user)

        self.assertEqual(summary["records"], {"clients": 0, "batches": 1, "devices": 2, "model_versions": 0})
        self.assertFalse(Batch.objects.filter(id=first.id).exists())
        self.assertEqual(Device.objects.filter(batch=first).count(), 0)
        self.assertTrue(Client.objects.filter(id=client.id).exists())
        self.assertTrue(DeviceModelVersion.objects.filter(id=product.id).exists())
        self.assertEqual(Device.objects.filter(batch=second).count(), 2)  # the other batch is untouched

    def test_removing_a_device_removes_only_that_device(self):
        _, _, (batch,) = make_tree("acme", ["aa1"])
        device = Device.objects.get(serial_number="aa100")

        RemovalService.remove(T.DEVICE, device.id, "Typo in serial number", self.user)

        self.assertFalse(Device.objects.filter(serial_number="aa100").exists())
        self.assertTrue(Device.objects.filter(serial_number="aa101").exists())
        self.assertTrue(Batch.objects.filter(id=batch.id).exists())

    def test_a_removed_serial_number_and_client_name_can_be_used_again(self):
        client, product, (batch,) = make_tree("acme", ["aa1"])
        device = Device.objects.get(serial_number="aa100")
        RemovalService.remove(T.DEVICE, device.id, "Typo", self.user)
        Device.objects.create(serial_number="aa100", batch=batch)  # no unique violation

        RemovalService.remove(T.CLIENT, client.id, "Mistake", self.user)
        make_client("acme")  # no unique violation

    def test_an_unused_model_version_can_be_removed(self):
        spare = make_model_version(model="spare", version="v9")

        summary = RemovalService.remove(T.MODEL_VERSION, spare.id, "Created by mistake", self.user)

        self.assertEqual(summary["records"]["model_versions"], 1)
        self.assertFalse(DeviceModelVersion.objects.filter(id=spare.id).exists())

    # --- the removal log ---

    def test_every_removed_record_gets_a_log_line_with_the_reason_and_the_user(self):
        client, _, _ = make_tree("acme", ["aa1", "bb2"])

        RemovalService.remove(T.CLIENT, client.id, "Created by mistake", self.user)

        log = RemovalLog.objects.all()
        self.assertEqual(log.count(), 7)  # 4 devices, 2 batches, 1 client
        self.assertEqual(set(log.values_list("reason", flat=True)), {"Created by mistake"})
        self.assertEqual(set(log.values_list("removed_by", flat=True)), {self.user.id})
        self.assertEqual(set(log.filter(record_type=T.CLIENT).values_list("record_label", flat=True)), {"acme"})
        self.assertEqual(set(log.filter(record_type=T.BATCH).values_list("record_label", flat=True)), {"aa1", "bb2"})
        self.assertEqual(
            set(log.filter(record_type=T.DEVICE).values_list("record_label", flat=True)),
            {"aa100", "aa101", "bb200", "bb201"},
        )

    def test_a_batch_log_line_keeps_its_client_and_product(self):
        _, product, (batch,) = make_tree("acme", ["aa1"], per_batch=0)

        RemovalService.remove(T.BATCH, batch.id, "Wrong batch", self.user)

        line = RemovalLog.objects.get(record_type=T.BATCH)
        self.assertEqual(line.record_id, batch.id)
        self.assertIn("client=acme", line.details)
        self.assertIn(f"product={product.model} {product.version}", line.details)

    # --- what blocks a removal ---

    def test_a_rental_blocks_the_device_its_batch_and_its_client(self):
        client, _, (batch,) = make_tree("acme", ["aa1"])
        device = Device.objects.get(serial_number="aa100")
        DeviceRental.objects.create(device=device, rental_client=make_client("renter"))
        before = counts()

        for record_type, record_id, expected in (
            (T.DEVICE, device.id, "it has rental history"),
            (T.BATCH, batch.id, "1 device with rental history"),
            (T.CLIENT, client.id, "1 device with rental history"),
        ):
            with self.subTest(record_type=record_type):
                with self.assertRaisesMessage(RemovalConflict, expected):
                    RemovalService.remove(record_type, record_id, "x", self.user)

        self.assertEqual(counts(), before)  # nothing removed, nothing logged

    def test_a_client_that_rented_a_device_cannot_be_removed(self):
        _, _, _ = make_tree("owner", ["aa1"])
        renter = make_client("renter")
        DeviceRental.objects.create(device=Device.objects.get(serial_number="aa100"), rental_client=renter)

        with self.assertRaisesMessage(RemovalConflict, "1 rental made out to it"):
            RemovalService.remove(T.CLIENT, renter.id, "x", self.user)
        self.assertTrue(Client.objects.filter(id=renter.id).exists())

    def test_a_scrapped_or_decommissioned_device_blocks_itself_and_its_batch_and_client(self):
        client, _, (batch,) = make_tree("acme", ["aa1"])
        device = Device.objects.get(serial_number="aa100")
        device.device_status = "SCRAPPED"
        device.save()
        before = counts()

        for record_type, record_id, expected in (
            (T.DEVICE, device.id, "it is scrapped and kept as history"),
            (T.BATCH, batch.id, "1 device scrapped or decommissioned"),
            (T.CLIENT, client.id, "1 device scrapped or decommissioned"),
        ):
            with self.subTest(record_type=record_type):
                with self.assertRaisesMessage(RemovalConflict, expected):
                    RemovalService.remove(record_type, record_id, "x", self.user)

        device.device_status = "DECOMMISSIONED"
        device.save()
        with self.assertRaisesMessage(RemovalConflict, "decommissioned"):
            RemovalService.remove(T.DEVICE, device.id, "x", self.user)
        self.assertEqual(counts(), before)

    def test_the_servicing_company_cannot_be_removed(self):
        company = make_client("us")
        CompanyProfile.objects.create(client=company, set_by=self.user)

        with self.assertRaisesMessage(RemovalConflict, "servicing company"):
            RemovalService.remove(T.CLIENT, company.id, "x", self.user)
        self.assertTrue(Client.objects.filter(id=company.id).exists())

    def test_a_model_version_used_by_a_batch_cannot_be_removed(self):
        _, product, _ = make_tree("acme", ["aa1"])

        with self.assertRaisesMessage(RemovalConflict, "it is used by 1 batch"):
            RemovalService.remove(T.MODEL_VERSION, product.id, "x", self.user)
        self.assertTrue(DeviceModelVersion.objects.filter(id=product.id).exists())

    def test_one_blocked_device_stops_the_whole_client_removal(self):
        # all-or-nothing: the clean devices and batches must stay when one device blocks
        client, _, _ = make_tree("acme", ["aa1", "bb2"])
        DeviceRental.objects.create(device=Device.objects.get(serial_number="bb201"), rental_client=make_client("renter"))
        before = counts()

        with self.assertRaises(RemovalConflict):
            RemovalService.remove(T.CLIENT, client.id, "x", self.user)

        self.assertEqual(counts(), before)

    def test_an_unknown_id_raises_does_not_exist(self):
        for record_type, model in (
            (T.CLIENT, Client), (T.BATCH, Batch), (T.DEVICE, Device), (T.MODEL_VERSION, DeviceModelVersion),
        ):
            with self.subTest(record_type=record_type):
                with self.assertRaises(model.DoesNotExist):
                    RemovalService.remove(record_type, 999999, "x", self.user)

    # --- the last guard ---

    def test_the_database_still_refuses_a_reference_the_service_did_not_check(self):
        # A department added later may reference devices in a way _plan knows nothing about.
        # Simulate that by hiding the blockers from the service: the PROTECT keys must still stop it.
        client, _, _ = make_tree("acme", ["aa1"], per_batch=1)
        DeviceRental.objects.create(device=Device.objects.get(serial_number="aa100"), rental_client=make_client("renter"))
        before = counts()
        real_plan = RemovalService._plan

        def blind_plan(record_type, record_id):
            plan = real_plan(record_type, record_id)
            plan["blockers"] = []
            return plan

        with mock.patch.object(RemovalService, "_plan", side_effect=blind_plan):
            with self.assertRaisesMessage(RemovalConflict, "still used by 1 rental"):
                RemovalService.remove(T.CLIENT, client.id, "x", self.user)

            preview = RemovalService.preview(T.CLIENT, client.id)

        self.assertFalse(preview["can_remove"])
        self.assertIn("still used by 1 rental", preview["blockers"][0])
        self.assertEqual(counts(), before)


# API layer
class RemovalApiTests(WarehouseAPITestCase):

    def get(self, name, record_id):
        return self.client.get(reverse(name, args=[record_id]))

    def post(self, name, record_id, reason="Created by mistake"):
        return self.client.post(reverse(name, args=[record_id]), {"reason": reason}, format="json")

    # --- preview ---

    def test_preview_returns_the_counts_and_removes_nothing(self):
        client, _, _ = make_tree("acme", ["aa1"])

        response = self.get("client-removal", client.id)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["records"], {"clients": 1, "batches": 1, "devices": 2, "model_versions": 0})
        self.assertEqual(response.data["blockers"], [])
        self.assertTrue(response.data["can_remove"])
        self.assertTrue(Client.objects.filter(id=client.id).exists())

    def test_preview_of_a_blocked_removal_is_still_a_200_with_the_reasons(self):
        client, _, _ = make_tree("acme", ["aa1"])
        DeviceRental.objects.create(device=Device.objects.get(serial_number="aa100"), rental_client=make_client("renter"))

        response = self.get("client-removal", client.id)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["can_remove"])
        self.assertEqual(response.data["blockers"], ["1 device with rental history"])

    # --- remove ---

    def test_removing_a_client_returns_200_with_a_message_and_the_counts(self):
        client, _, _ = make_tree("acme", ["aa1"])

        response = self.post("client-removal", client.id)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["message"], "Client removed, with 1 batch and 2 devices.")
        self.assertEqual(response.data["records"], {"clients": 1, "batches": 1, "devices": 2, "model_versions": 0})
        self.assertFalse(Client.objects.filter(id=client.id).exists())

    def test_removing_a_batch_a_device_and_a_model_version_return_their_own_messages(self):
        _, _, (batch,) = make_tree("acme", ["aa1"])
        spare = make_model_version(model="spare", version="v9")
        device = Device.objects.get(serial_number="aa100")

        self.assertEqual(self.post("device-removal", device.id).data["message"], "Device removed.")
        self.assertEqual(self.post("batch-removal", batch.id).data["message"], "Batch removed, with 1 device.")
        self.assertEqual(self.post("version-removal", spare.id).data["message"], "Model version removed.")

    def test_the_log_records_the_signed_in_user_and_the_reason(self):
        client, _, _ = make_tree("acme", ["aa1"], per_batch=0)

        self.post("client-removal", client.id, reason="  Entered twice  ")

        line = RemovalLog.objects.get(record_type=T.CLIENT)
        self.assertEqual((line.reason, line.removed_by), ("Entered twice", self.user))

    # --- bad input (400) ---

    def test_a_missing_blank_or_over_long_reason_returns_400_and_removes_nothing(self):
        client, _, _ = make_tree("acme", ["aa1"])

        for body, message in (
            ({}, "A reason is required."),
            ({"reason": "   "}, "A reason is required."),
            ({"reason": "a" * 256}, "The reason must be 255 characters or fewer."),
        ):
            with self.subTest(body=str(body)[:20]):
                response = self.client.post(reverse("client-removal", args=[client.id]), body, format="json")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data["error"], message)

        self.assertTrue(Client.objects.filter(id=client.id).exists())
        self.assertEqual(RemovalLog.objects.count(), 0)

    # --- refusals (404, 409) ---

    def test_an_unknown_id_returns_404_on_preview_and_on_remove(self):
        for name in ("client-removal", "batch-removal", "device-removal", "version-removal"):
            with self.subTest(name=name):
                self.assertEqual(self.get(name, 999999).status_code, status.HTTP_404_NOT_FOUND)
                response = self.post(name, 999999)
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
                self.assertIn("not found", response.data["error"])

    def test_a_blocked_removal_returns_409_with_the_reason_and_removes_nothing(self):
        client, _, _ = make_tree("acme", ["aa1"])
        DeviceRental.objects.create(device=Device.objects.get(serial_number="aa100"), rental_client=make_client("renter"))
        before = counts()

        response = self.post("client-removal", client.id)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIsInstance(response.data["error"], str)  # the frontend renders this directly
        self.assertIn("rental history", response.data["error"])
        self.assertEqual(counts(), before)

    # --- permissions ---

    def test_other_departments_are_forbidden_and_nothing_is_removed(self):
        client, _, _ = make_tree("acme", ["aa1"])
        self.authenticate_as(make_user(department=OTHER_DEPARTMENT))

        self.assertEqual(self.get("client-removal", client.id).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.post("client-removal", client.id).status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Client.objects.filter(id=client.id).exists())

    def test_anonymous_users_are_rejected(self):
        client, _, _ = make_tree("acme", ["aa1"])
        self.authenticate_as(None)

        self.assertEqual(self.get("client-removal", client.id).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.post("client-removal", client.id).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertTrue(Client.objects.filter(id=client.id).exists())


class DeviceLookupApiTests(WarehouseAPITestCase):

    def lookup(self, serial_number=None):
        params = {} if serial_number is None else {"serial_number": serial_number}
        return self.client.get(reverse("device-lookup"), params)

    def test_finds_the_device_normalising_the_serial_number(self):
        _, _, (batch,) = make_tree("acme", ["aa1"])
        device = Device.objects.get(serial_number="aa100")

        response = self.lookup("  AA100 ")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {
            "id": device.id,
            "serial_number": "aa100",
            "batch_code": "aa1",
            "client_name": "acme",
            "model": batch.model_version.model,
            "version": batch.model_version.version,
            "device_status": "ACTIVE",
        })

    def test_missing_serial_number_returns_400_and_unknown_returns_404(self):
        self.assertEqual(self.lookup().status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.lookup("   ").status_code, status.HTTP_400_BAD_REQUEST)

        response = self.lookup("nope")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.data["error"], "No device found with serial number 'nope'.")

    def test_other_departments_are_forbidden(self):
        make_tree("acme", ["aa1"])
        self.authenticate_as(make_user(department=OTHER_DEPARTMENT))

        self.assertEqual(self.lookup("aa100").status_code, status.HTTP_403_FORBIDDEN)