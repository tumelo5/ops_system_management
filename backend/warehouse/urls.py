from django.urls import path

from .views import (
    # Clients, models, versions, batches
    BulkClientsView,
    BulkClientsLinkingView,
    ClientsAwaitingLinkingView,
    ValidateSelectionView,
    ExistingClientBatchView,
    ClientListView,
    ModelListView,
    ModelVersionListView,

    # Corrections
    ClientCorrectionView,
    DeviceModelCorrectionView,
    DeviceModelVersionCorrectionView,
    BatchCodeLookupView,
    BatchCodeCorrectionView,

    # Removals (Correct Info)
    DeviceLookupView,
    ClientRemovalView,
    BatchRemovalView,
    DeviceRemovalView,
    ModelVersionRemovalView,

    # Devices
    ScanDeviceView,
    
    # Rentals and company
    DeviceRentalView,
    RentableCheckView,
    ActiveRentalView,
    EndRentalsView,
    CompanyView,
)

urlpatterns = [
    # Clients: Add Clients, Linking ---
    path("clients/bulk/base/", BulkClientsView.as_view(), name="clients-bulk-base"),
    path("clients/bulk/links/", BulkClientsLinkingView.as_view(), name="clients-bulk-links"),
    path("clients/awaiting-linking/", ClientsAwaitingLinkingView.as_view(), name="clients-awaiting-linking"),

    # Clients: Existing Client ---
    path("clients/existing/validate/", ValidateSelectionView.as_view(), name="clients-existing-validate"),
    path("clients/existing/batch/", ExistingClientBatchView.as_view(), name="clients-existing-batch"),

    # Dropdown lookups ---
    path("clients/list/", ClientListView.as_view(), name="clients-list"),
    path("models/list/", ModelListView.as_view(), name="models-list"),
    path("versions/list/", ModelVersionListView.as_view(), name="versions-list"),

    # Corrections (Correct Info tab) ---
    path("clients/<int:client_id>/correct/", ClientCorrectionView.as_view(), name="client-correction"),
    path("models/correct/", DeviceModelCorrectionView.as_view(), name="model-correction"),
    path("versions/<int:version_id>/correct/", DeviceModelVersionCorrectionView.as_view(), name="version-correction"),
    path("batch-codes/lookup/", BatchCodeLookupView.as_view(), name="batch-code-lookup"),
    path("batch-codes/<int:batch_id>/correct/", BatchCodeCorrectionView.as_view(), name="batch-code-correction"),

    # Removals (Correct Info tab): GET previews, POST removes the record and everything below it ---
    path("devices/lookup/", DeviceLookupView.as_view(), name="device-lookup"),  # serial number -> device id
    path("clients/<int:client_id>/removal/", ClientRemovalView.as_view(), name="client-removal"),
    path("batches/<int:batch_id>/removal/", BatchRemovalView.as_view(), name="batch-removal"),
    path("devices/<int:device_id>/removal/", DeviceRemovalView.as_view(), name="device-removal"),
    path("versions/<int:version_id>/removal/", ModelVersionRemovalView.as_view(), name="version-removal"),

    # Devices: scan and confirm ---
    path("devices/", ScanDeviceView.as_view(), name="devices"),  # same view as devices/scan/, kept for existing callers
    path("devices/scan/", ScanDeviceView.as_view(), name="devices-scan"),

    # Rentals ---
    # POST - Warehouse assigns company-owned devices to a client (bulk)
    path("devices/rentals/", DeviceRentalView.as_view(), name="device-rental-create"),
    # GET  - ?serial_number=...  scan on Assign Rental -> can this device be rented?
    path("devices/rentals/check/", RentableCheckView.as_view(), name="device-rental-check"),
    # GET  - ?serial_number=...  scan on End Rental -> active rental details
    path("devices/rentals/active/", ActiveRentalView.as_view(), name="device-rental-active"),
    # POST - { rental_ids, end_date }  close MANY rentals, all-or-nothing
    path("devices/rentals/end/bulk/", EndRentalsView.as_view(), name="device-rental-end-bulk"),

    # Company (the servicing company, set once) ---
    path("company/", CompanyView.as_view(), name="company"),
]