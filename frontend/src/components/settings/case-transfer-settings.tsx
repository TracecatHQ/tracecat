"use client"

import { DownloadIcon, Undo2Icon, UploadIcon } from "lucide-react"
import { useRef, useState } from "react"
import type {
  BundleFormat,
  CaseExportJobRead,
  CaseImportJobRead,
  CaseNumberConflict,
  TransferStatus,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { toast } from "@/components/ui/use-toast"
import {
  isTransferActive,
  useCaseExportJobs,
  useCaseImportJobs,
} from "@/hooks/use-case-transfer"
import { getApiErrorDetail } from "@/lib/errors"
import { formatFileSize } from "@/lib/utils"

const RETENTION_DAYS = ["1", "2", "3", "4", "5", "6", "7"] as const
const DEFAULT_RETENTION_DAYS = "3"

const STATUS_LABELS: Record<TransferStatus, string> = {
  queued: "Queued",
  running: "Running",
  completed: "Completed",
  failed: "Failed",
  undoing: "Undoing",
  undone: "Undone",
  expired: "Expired",
}

function isBundleFormat(value: string): value is BundleFormat {
  return value === "parquet" || value === "csv"
}

function isCaseNumberConflict(value: string): value is CaseNumberConflict {
  return value === "fail" || value === "renumber"
}

/** A local date such as `2026-01-31` as the UTC instant that day starts. */
function startOfDay(value: string): string | null {
  if (!value) {
    return null
  }
  const date = new Date(`${value}T00:00:00`)
  return Number.isNaN(date.getTime()) ? null : date.toISOString()
}

function formatTime(value: string | null | undefined): string {
  return value ? new Date(value).toLocaleString() : ""
}

function showError(title: string, error: unknown) {
  toast({
    title,
    description: getApiErrorDetail(error) ?? "Try again.",
    variant: "destructive",
  })
}

function StatusBadge({ status }: { status: TransferStatus }) {
  return (
    <Badge
      variant={status === "failed" ? "destructive" : "secondary"}
      className="font-normal"
    >
      {STATUS_LABELS[status]}
    </Badge>
  )
}

function exportSummary(job: CaseExportJobRead): string {
  if (job.status === "failed") {
    return job.error ?? "The export failed."
  }
  if (job.status === "expired") {
    return "The bundle was deleted."
  }
  if (job.status !== "completed" || !job.result) {
    const total = job.progress.total_cases ?? 0
    return `${job.progress.exported_cases ?? 0} of ${total} cases`
  }
  const parts = [
    `${job.result.cases ?? 0} cases`,
    formatFileSize(job.result.size ?? 0),
    job.params.format === "csv" ? "CSV" : "Parquet",
  ]
  if (job.expires_at) {
    parts.push(`expires ${formatTime(job.expires_at)}`)
  }
  return parts.join(" · ")
}

function importSummary(job: CaseImportJobRead): string {
  if (job.status === "failed") {
    return job.error ?? "The import failed."
  }
  if (job.status === "undone") {
    return "The imported cases were deleted."
  }
  const report = job.report
  if (job.status !== "completed" || !report) {
    const total = job.progress.total_cases ?? 0
    return `${job.progress.stage ?? "queued"}: ${job.progress.imported_cases ?? 0} of ${total} cases`
  }
  const parts = [
    `${report.cases_imported ?? 0} of ${report.cases_in_bundle ?? 0} cases ${job.dry_run ? "can be imported" : "imported"}`,
  ]
  if (report.cases_skipped) {
    parts.push(`${report.cases_skipped} already imported`)
  }
  if (report.cases_renumbered) {
    parts.push(`${report.cases_renumbered} renumbered`)
  }
  if (report.sessions_imported) {
    parts.push(`${report.sessions_imported} chat sessions`)
  }
  return parts.join(" · ")
}

/** Start case exports and download their bundles. */
function CaseExportSettings({ workspaceId }: { workspaceId: string }) {
  const {
    exportJobs,
    exportJobsError,
    createExport,
    createExportPending,
    getDownload,
  } = useCaseExportJobs(workspaceId)
  const [createdAfter, setCreatedAfter] = useState("")
  const [createdBefore, setCreatedBefore] = useState("")
  const [format, setFormat] = useState<BundleFormat>("parquet")
  const [includeSessions, setIncludeSessions] = useState(false)
  const [includeAttachments, setIncludeAttachments] = useState(true)
  const [retentionDays, setRetentionDays] = useState(DEFAULT_RETENTION_DAYS)

  async function startExport() {
    const after = startOfDay(createdAfter)
    const before = startOfDay(createdBefore)
    if (after && before && after >= before) {
      toast({
        title: "Check the date range",
        description: "The start date must be before the end date.",
        variant: "destructive",
      })
      return
    }
    try {
      await createExport({
        created_after: after,
        created_before: before,
        format,
        include_sessions: includeSessions,
        include_attachment_bytes: includeAttachments,
        retention_days: Number(retentionDays),
      })
    } catch (error) {
      showError("Could not start the export", error)
    }
  }

  async function download(jobId: string) {
    try {
      const { url } = await getDownload(jobId)
      window.location.assign(url)
    } catch (error) {
      showError("Could not download the bundle", error)
    }
  }

  return (
    <>
      <SettingsSection title="Export cases">
        <SettingsCard>
          <SettingsRow
            label="Created from"
            description="Leave empty to start from the oldest case."
          >
            <Input
              type="date"
              aria-label="Created from"
              className="h-8 w-40"
              value={createdAfter}
              onChange={(event) => setCreatedAfter(event.target.value)}
            />
          </SettingsRow>
          <SettingsRow
            label="Created before"
            description="Leave empty to include cases up to now."
          >
            <Input
              type="date"
              aria-label="Created before"
              className="h-8 w-40"
              value={createdBefore}
              onChange={(event) => setCreatedBefore(event.target.value)}
            />
          </SettingsRow>
          <SettingsRow
            label="Format"
            description="Only Parquet bundles can be imported again."
          >
            <Select
              value={format}
              onValueChange={(value) => {
                if (isBundleFormat(value)) {
                  setFormat(value)
                }
              }}
            >
              <SelectTrigger aria-label="Format" className="h-8 w-40">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="parquet">Parquet</SelectItem>
                <SelectItem value="csv">CSV</SelectItem>
              </SelectContent>
            </Select>
          </SettingsRow>
          <SettingsRow
            label="Chat sessions"
            description="Include agent chats of the cases. Tool output can hold sensitive data."
          >
            <Switch
              aria-label="Chat sessions"
              checked={includeSessions}
              onCheckedChange={setIncludeSessions}
            />
          </SettingsRow>
          <SettingsRow
            label="Attachment contents"
            description="Include the files, not only their names and hashes."
          >
            <Switch
              aria-label="Attachment contents"
              checked={includeAttachments}
              onCheckedChange={setIncludeAttachments}
            />
          </SettingsRow>
          <SettingsRow
            label="Keep bundle for"
            description="The bundle is deleted after this many days."
          >
            <Select value={retentionDays} onValueChange={setRetentionDays}>
              <SelectTrigger aria-label="Keep bundle for" className="h-8 w-40">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {RETENTION_DAYS.map((days) => (
                  <SelectItem key={days} value={days}>
                    {days === "1" ? "1 day" : `${days} days`}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </SettingsRow>
          <SettingsRow label="Run the export in the background">
            <Button
              size="sm"
              variant="outline"
              disabled={createExportPending}
              onClick={startExport}
            >
              Export cases
            </Button>
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>
      <SettingsSection title="Exports">
        <SettingsCard>
          {exportJobsError ? (
            <SettingsRow label="Could not load exports" />
          ) : null}
          {exportJobs?.length === 0 ? (
            <SettingsRow
              label="No exports yet"
              description="Finished bundles are listed here until they are deleted."
            />
          ) : null}
          {exportJobs?.map((job) => (
            <SettingsRow
              key={job.id}
              label={
                <span className="flex items-center gap-2">
                  {formatTime(job.created_at)}
                  <StatusBadge status={job.status} />
                </span>
              }
              description={exportSummary(job)}
            >
              {job.can_download ? (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => download(job.id)}
                >
                  <DownloadIcon className="mr-2 size-3.5" />
                  Download
                </Button>
              ) : null}
            </SettingsRow>
          ))}
        </SettingsCard>
      </SettingsSection>
    </>
  )
}

/** A bundle that was uploaded and the dry run that checked it. */
interface CheckedUpload {
  uploadId: string
  fileName: string
  dryRunJobId: string
}

/** Check a bundle, import it, and undo imports. */
function CaseImportSettings({ workspaceId }: { workspaceId: string }) {
  const {
    importJobs,
    importJobsError,
    uploadBundle,
    uploadPending,
    createImport,
    createImportPending,
    undoImport,
    undoPending,
  } = useCaseImportJobs(workspaceId)
  const fileInput = useRef<HTMLInputElement>(null)
  const [file, setFile] = useState<File | null>(null)
  const [conflict, setConflict] = useState<CaseNumberConflict>("fail")
  const [checked, setChecked] = useState<CheckedUpload | null>(null)
  const [undoJobId, setUndoJobId] = useState<string | null>(null)
  // Undo deletes cases, so it needs the delete permission as well.
  const canDeleteCases = useScopeCheck("case:delete")

  const dryRun = importJobs?.find((job) => job.id === checked?.dryRunJobId)
  const importRunning = importJobs?.some(
    (job) => !job.dry_run && isTransferActive(job.status)
  )
  const canImport =
    checked !== null &&
    dryRun?.status === "completed" &&
    dryRun.report?.blocking !== true &&
    dryRun.on_case_number_conflict === conflict &&
    !importRunning

  async function check() {
    if (!file) {
      return
    }
    try {
      const upload = await uploadBundle(file)
      const job = await createImport({
        upload_id: upload.upload_id,
        dry_run: true,
        on_case_number_conflict: conflict,
        file_name: file.name,
      })
      setChecked({
        uploadId: upload.upload_id,
        fileName: file.name,
        dryRunJobId: job.id,
      })
    } catch (error) {
      showError("Could not check the bundle", error)
    }
  }

  async function runImport() {
    if (!checked) {
      return
    }
    try {
      await createImport({
        upload_id: checked.uploadId,
        dry_run: false,
        on_case_number_conflict: conflict,
        file_name: checked.fileName,
      })
      setChecked(null)
      setFile(null)
      if (fileInput.current) {
        fileInput.current.value = ""
      }
    } catch (error) {
      showError("Could not start the import", error)
    }
  }

  async function undo() {
    if (!undoJobId) {
      return
    }
    try {
      await undoImport(undoJobId)
    } catch (error) {
      showError("Could not undo the import", error)
    } finally {
      setUndoJobId(null)
    }
  }

  return (
    <>
      <SettingsSection title="Import cases">
        <SettingsCard>
          <SettingsRow
            label="Bundle"
            description="A Parquet bundle exported from a Tracecat workspace."
          >
            <Input
              ref={fileInput}
              type="file"
              accept=".zip,application/zip"
              aria-label="Bundle"
              className="h-8 w-40 text-xs sm:w-64"
              onChange={(event) => {
                setFile(event.target.files?.[0] ?? null)
                setChecked(null)
              }}
            />
          </SettingsRow>
          <SettingsRow
            label="Case number already used"
            description="Stop before writing anything, or give the imported case a new number."
          >
            <Select
              value={conflict}
              onValueChange={(value) => {
                if (isCaseNumberConflict(value)) {
                  setConflict(value)
                }
              }}
            >
              <SelectTrigger
                aria-label="Case number already used"
                className="h-8 w-40"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="fail">Stop the import</SelectItem>
                <SelectItem value="renumber">Renumber</SelectItem>
              </SelectContent>
            </Select>
          </SettingsRow>
          <SettingsRow
            label="Check, then import"
            description="The check writes nothing. Imported chats are read-only, and no triggers or notifications run."
          >
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                variant="outline"
                disabled={!file || uploadPending || createImportPending}
                onClick={check}
              >
                <UploadIcon className="mr-2 size-3.5" />
                Check bundle
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={!canImport || createImportPending}
                onClick={runImport}
              >
                Import cases
              </Button>
            </div>
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>
      <SettingsSection title="Imports">
        <SettingsCard>
          {importJobsError ? (
            <SettingsRow label="Could not load imports" />
          ) : null}
          {importJobs?.length === 0 ? (
            <SettingsRow
              label="No imports yet"
              description="Checks and imports are listed here with their reports."
            />
          ) : null}
          {importJobs?.map((job) => (
            <div key={job.id}>
              <SettingsRow
                label={
                  <span className="flex items-center gap-2">
                    {job.file_name ?? formatTime(job.created_at)}
                    <Badge variant="outline" className="font-normal">
                      {job.dry_run ? "Check" : "Import"}
                    </Badge>
                    <StatusBadge status={job.status} />
                  </span>
                }
                description={`${formatTime(job.created_at)} · ${importSummary(job)}`}
              >
                {canDeleteCases === true &&
                job.can_undo &&
                job.report?.cases_imported !== 0 ? (
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={undoPending}
                    onClick={() => setUndoJobId(job.id)}
                  >
                    <Undo2Icon className="mr-2 size-3.5" />
                    Undo
                  </Button>
                ) : null}
              </SettingsRow>
              {job.report?.issues?.length ? (
                <ul className="space-y-1 px-4 pb-3 text-xs text-muted-foreground">
                  {job.report.issues.map((issue) => (
                    <li key={issue.code}>
                      {issue.message}
                      {issue.count ? ` (${issue.count})` : ""}
                    </li>
                  ))}
                </ul>
              ) : null}
            </div>
          ))}
        </SettingsCard>
      </SettingsSection>
      <AlertDialog
        open={undoJobId !== null}
        onOpenChange={(open) => {
          if (!open) {
            setUndoJobId(null)
          }
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Undo this import?</AlertDialogTitle>
            <AlertDialogDescription>
              Every case this import created is deleted, including changes made
              to those cases since. This cannot be reversed.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={undo}>
              Delete imported cases
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

/** Props for {@link CaseTransferSettings}. */
export interface CaseTransferSettingsProps {
  workspaceId: string
  /** The user holds `case:export`. */
  canExport: boolean
  /** The user holds `case:import`. */
  canImport: boolean
}

/** Workspace settings for exporting cases to a bundle and importing one. */
export function CaseTransferSettings({
  workspaceId,
  canExport,
  canImport,
}: CaseTransferSettingsProps) {
  return (
    <>
      {canExport ? <CaseExportSettings workspaceId={workspaceId} /> : null}
      {canImport ? <CaseImportSettings workspaceId={workspaceId} /> : null}
    </>
  )
}
