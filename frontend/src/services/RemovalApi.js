import api from "./axios";

// ---------- Removal (Correct Info) ----------
// Remove a record that was created by mistake, together with everything below it:
//   client  -> its batches and their devices
//   batch   -> its devices
//   device  -> just the device
//   version -> a model/version that no batch uses
// The backend refuses the whole removal if anything in that tree has history
// (a rental, a scrapped or decommissioned device, the servicing company).
//
// type: "client" | "batch" | "device" | "version"   id: the record's id
const PATHS = {
  client: "clients",
  batch: "batches",
  device: "devices",
  version: "versions",
};

const removalUrl = (type, id) => {
  if (!PATHS[type]) throw new Error(`Unknown removal type: ${type}`);
  return `/warehouse/${PATHS[type]}/${id}/removal/`;
};

// Find a batch id from its batch code (the removal endpoints work by id)
// response: { id, batch_code, client_name, model, version, correctable }
// Skip this one if the batch code correction form already has an equivalent call.
export const lookupBatchCode = async (batchCode) =>
  (await api.get("/warehouse/batch-codes/lookup/", {
    params: { batch_code: batchCode },
  })).data;

// Find a device id from its serial number (the removal endpoints work by id)
// response: { id, serial_number, batch_code, client_name, model, version, device_status }
export const lookupDevice = async (serialNumber) =>
  (await api.get("/warehouse/devices/lookup/", {
    params: { serial_number: serialNumber },
  })).data;

// What a removal would do, without doing it. Always 200 when the record exists.
// response: { records: { clients, batches, devices, model_versions },
//             blockers: [string], can_remove: boolean }
export const previewRemoval = async (type, id) =>
  (await api.get(removalUrl(type, id))).data;

// Perform the removal. reason is required (max 255 characters) and is kept in the removal log.
// response: { message, records: { clients, batches, devices, model_versions } }
// errors (error.response.data.error is a string): 400 reason missing or too long,
//   404 record not found, 409 refused because something below it has history
export const removeRecord = async (type, id, reason) =>
  (await api.post(removalUrl(type, id), { reason })).data;