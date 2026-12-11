import React, { useState, useEffect, useCallback, useRef } from 'react';
import { getExistingClients } from '../../../../services/ClientApi';
import { getExistingModels, getVersionsByModel } from '../../../../services/ModelApi';
import {
  lookupBatchCode,
  lookupDevice,
  previewRemoval,
  removeRecord,
} from '../../../../services/RemovalApi';
import './removal-panel.css';

// ---------------------------------------------------------
// Remove an entry created by mistake. The backend removes the
// record together with everything below it, or refuses the whole
// removal when any of it has history. The preview says which.
// ---------------------------------------------------------

const RECORD_TYPES = [
  { value: 'client', label: 'Client' },
  { value: 'batch', label: 'Batch' },
  { value: 'device', label: 'Device' },
  { value: 'version', label: 'Model version' },
];

const HINTS = {
  client:
    'The client is removed together with its batches and their devices. The removal is refused if any of them has history, such as a rental, a scrapped or decommissioned device, or if the client is the servicing company.',

  batch:
    'The batch is removed together with its devices. The removal is refused if any of those devices is scrapped, decommissioned or has rental history.',

  device:
    'Only this device is removed. The removal is refused if it is scrapped, decommissioned or has rental history.',

  version:
    'The model version is removed only if no batch uses it.',
};

const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`;

// "1 client", "2 batches", "6 devices": only the kinds that are actually removed
function summaryLines(records) {
  const lines = [];
  if (records.clients) lines.push(plural(records.clients, 'client', 'clients'));
  if (records.batches) lines.push(plural(records.batches, 'batch', 'batches'));
  if (records.devices) lines.push(plural(records.devices, 'device', 'devices'));
  if (records.model_versions) {
    lines.push(plural(records.model_versions, 'model version', 'model versions'));
  }
  return lines;
}

const errorText = (err, fallback) => err?.response?.data?.error || fallback;

export default function RemovalPanel({ notify, clearBanner }) {
  const [recordType, setRecordType] = useState('client');

  const [clients, setClients] = useState([]);
  const [models, setModels] = useState([]);
  const [versions, setVersions] = useState([]);

  const [selectedModel, setSelectedModel] = useState('');
  const [selected, setSelected] = useState('');

  // Batch and device are found by typing a batch code or serial number
  const [codeInput, setCodeInput] = useState('');
  const [found, setFound] = useState(null);
  const [finding, setFinding] = useState(false);

  const [preview, setPreview] = useState(null);
  const [previewing, setPreviewing] = useState(false);
  const [previewKey, setPreviewKey] = useState(0);

  const [reason, setReason] = useState('');
  const [submitting, setSubmitting] = useState(false);

  // notify can change identity on every render; keep it out of effect dependencies
  const notifyRef = useRef(notify);
  notifyRef.current = notify;

  const loadLists = useCallback(() => {
    getExistingClients().then(setClients).catch(() => {});
    getExistingModels().then(setModels).catch(() => {});
  }, []);

  useEffect(() => {
    loadLists();
  }, [loadLists]);

  useEffect(() => {
    if (recordType !== 'version' || !selectedModel) {
      setVersions([]);
      return;
    }
    getVersionsByModel(selectedModel)
      .then(setVersions)
      .catch(() => {});
  }, [recordType, selectedModel]);

  const uniqueModels = [
    ...new Map(models.map((m) => [m.model, m])).values(),
  ];

  const options =
    recordType === 'client'
      ? clients.map((c) => ({ value: c.id, label: c.client_name }))
      : versions.map((v) => ({ value: v.id, label: v.version }));

  const usesLookup = recordType === 'batch' || recordType === 'device';
  const targetId = usesLookup ? found?.id : selected;

  // What would this removal do? Runs whenever the chosen record changes.
  useEffect(() => {
    setPreview(null);
    if (!targetId) return undefined;

    let cancelled = false;
    setPreviewing(true);

    previewRemoval(recordType, targetId)
      .then((data) => {
        if (!cancelled) setPreview(data);
      })
      .catch((err) => {
        if (!cancelled) {
          notifyRef.current('error', errorText(err, 'Could not check the removal.'));
        }
      })
      .finally(() => {
        if (!cancelled) setPreviewing(false);
      });

    return () => {
      cancelled = true;
    };
  }, [recordType, targetId, previewKey]);

  const clearSelection = () => {
    setSelectedModel('');
    setSelected('');
    setCodeInput('');
    setFound(null);
    setPreview(null);
    setReason('');
  };

  const handleTypeChange = (value) => {
    setRecordType(value);
    clearSelection();
    clearBanner();
  };

  const handleFind = async () => {
    const value = codeInput.trim();
    if (!value) return;

    clearBanner();
    setFinding(true);
    setFound(null);

    try {
      if (recordType === 'batch') {
        const data = await lookupBatchCode(value);
        setFound({
          id: data.id,
          rows: [
            ['Batch code', data.batch_code],
            ['Client', data.client_name],
            ['Model', data.model],
            ['Version', data.version],
          ],
        });
      } else {
        const data = await lookupDevice(value);
        setFound({
          id: data.id,
          rows: [
            ['Serial number', data.serial_number],
            ['Batch code', data.batch_code],
            ['Client', data.client_name],
            ['Model', data.model],
            ['Version', data.version],
            ['Status', data.device_status],
          ],
        });
      }
    } catch (err) {
      notify('error', errorText(err, 'Could not find that entry.'));
    } finally {
      setFinding(false);
    }
  };

  const canRemove =
    !submitting &&
    !previewing &&
    Boolean(preview?.can_remove) &&
    reason.trim().length > 0;

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!canRemove) return;

    setSubmitting(true);
    clearBanner();

    try {
      const result = await removeRecord(recordType, targetId, reason.trim());
      notify('success', result.message);
      clearSelection();
      loadLists();
    } catch (err) {
      notify('error', errorText(err, 'Something went wrong.'));
      // The record may have changed since the preview: check it again
      setPreviewKey((key) => key + 1);
    } finally {
      setSubmitting(false);
    }
  };

  const lines = preview ? summaryLines(preview.records) : [];

  return (
    <form className="removal-panel" onSubmit={handleSubmit}>

      {/* STEP 1: Identify the entry */}

      <div className="correction-panel__section">

        <h3 className="correction-panel__section-title">
          1. Identify the entry
        </h3>

        <p className="correction-panel__section-description">
          Select the entry that was created by mistake.
        </p>

        <label
          className="correction-panel__field-label"
          htmlFor="removal-type"
        >
          Entry type
        </label>

        <div className="bulk-workflow__fields">
          <div className="bulk-workflow__field">
            <select
              id="removal-type"
              value={recordType}
              onChange={(e) => handleTypeChange(e.target.value)}
            >
              {RECORD_TYPES.map((type) => (
                <option key={type.value} value={type.value}>
                  {type.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        {recordType === 'client' && (
          <>
            <label
              className="correction-panel__field-label"
              htmlFor="removal-client"
            >
              Existing client
            </label>

            <div className="bulk-workflow__fields">
              <div className="bulk-workflow__field">
                <select
                  id="removal-client"
                  value={selected}
                  onChange={(e) => {
                    setSelected(e.target.value);
                    setReason('');
                  }}
                >
                  <option value="">Select the client to remove</option>
                  {options.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>
          </>
        )}

        {recordType === 'version' && (
          <>
            <label
              className="correction-panel__field-label"
              htmlFor="removal-model"
            >
              Model
            </label>

            <div className="bulk-workflow__fields">
              <div className="bulk-workflow__field">
                <select
                  id="removal-model"
                  value={selectedModel}
                  onChange={(e) => {
                    setSelectedModel(e.target.value);
                    setSelected('');
                    setReason('');
                  }}
                >
                  <option value="">Select a model</option>
                  {uniqueModels.map((m) => (
                    <option key={m.model} value={m.model}>
                      {m.model}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <label
              className="correction-panel__field-label"
              htmlFor="removal-version"
            >
              Version
            </label>

            <div className="bulk-workflow__fields">
              <div className="bulk-workflow__field">
                <select
                  id="removal-version"
                  value={selected}
                  onChange={(e) => {
                    setSelected(e.target.value);
                    setReason('');
                  }}
                  disabled={!selectedModel}
                >
                  <option value="">Select the version to remove</option>
                  {options.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>
          </>
        )}

        {usesLookup && (
          <>
            <label
              className="correction-panel__field-label"
              htmlFor="removal-code"
            >
              {recordType === 'batch' ? 'Batch code' : 'Serial number'}
            </label>

            <div className="removal-panel__find-row">
              <div className="bulk-workflow__field">
                <input
                  id="removal-code"
                  type="text"
                  placeholder={
                    recordType === 'batch'
                      ? 'Enter the batch code'
                      : 'Enter or scan the serial number'
                  }
                  value={codeInput}
                  onChange={(e) => {
                    setCodeInput(e.target.value);
                    setFound(null);
                    setReason('');
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      handleFind();
                    }
                  }}
                />
              </div>

              <button
                type="button"
                className="removal-panel__find-btn"
                onClick={handleFind}
                disabled={finding || !codeInput.trim()}
              >
                {finding ? 'Finding…' : 'Find'}
              </button>
            </div>

            {found && (
              <div className="correction-panel__batch-details">
                <table className="correction-panel__batch-table">
                  <tbody>
                    {found.rows.map(([label, value]) => (
                      <tr key={label}>
                        <th scope="row">{label}</th>
                        <td>{value}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </>
        )}

      </div>


      {/* STEP 2: What will be removed */}

      <div className="correction-panel__section">

        <h3 className="correction-panel__section-title">
          2. Review what will be removed
        </h3>

        <p className="correction-panel__section-description">
          Everything below the entry is removed with it, or the removal is refused as a whole.
        </p>

        {!targetId && (
          <p className="correction-panel__empty">
            Select an entry to see what will be removed.
          </p>
        )}

        {targetId && previewing && (
          <p className="correction-panel__empty">Checking…</p>
        )}

        {preview && preview.can_remove && (
          <div className="removal-panel__summary">
            <p className="removal-panel__summary-title">
              This will remove
            </p>
            <ul className="removal-panel__summary-list">
              {lines.map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
          </div>
        )}

        {preview && !preview.can_remove && (
          <div className="removal-panel__summary removal-panel__summary--blocked">
            <p className="removal-panel__summary-title">
              This entry can’t be removed
            </p>
            <ul className="removal-panel__summary-list">
              {preview.blockers.map((blocker) => (
                <li key={blocker}>{blocker}</li>
              ))}
            </ul>
          </div>
        )}

      </div>


      {/* STEP 3: Reason */}

      <div className="correction-panel__section">

        <h3 className="correction-panel__section-title">
          3. Record the reason
        </h3>

        <p className="correction-panel__section-description">
          The reason is kept in the removal log with your name and the time.
        </p>

        <div className="bulk-workflow__fields">
          <div className="bulk-workflow__field">
            <label
              className="correction-panel__field-label"
              htmlFor="removal-reason"
            >
              Reason for removal
            </label>

            <input
              id="removal-reason"
              type="text"
              maxLength={255}
              placeholder="e.g. Created by mistake"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              disabled={!preview?.can_remove}
            />
          </div>
        </div>

      </div>


      {/* IMPACT */}

      <div className="correction-panel__impact">

        <span className="correction-panel__impact-icon">
          ⓘ
        </span>

        <div>
          <p className="correction-panel__impact-title">
            Impact of removal
          </p>

          <p className="correction-panel__impact-text">
            {HINTS[recordType]}
          </p>
        </div>

      </div>


      {/* ACTION */}

      <div className="bulk-workflow__actions">
        <button
          type="submit"
          className="bulk-workflow__btn removal-panel__btn--danger"
          disabled={!canRemove}
        >
          {submitting ? 'Removing…' : 'Remove'}
        </button>
      </div>

    </form>
  );
}
