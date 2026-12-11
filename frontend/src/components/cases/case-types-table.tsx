"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { CopyIcon, CopyPlusIcon, PencilIcon, Trash2Icon } from "lucide-react"
import type { CaseTypeReadMinimal } from "@/client"
import { CaseTypeIcon } from "@/components/cases/case-type-badge"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { ScrollArea, ScrollBar } from "@/components/ui/scroll-area"
import { shortTimeAgo } from "@/lib/utils"

const HEADER_HEIGHT = 32
const GRID_TEMPLATE_COLUMNS =
  "minmax(160px, 1fr) 180px minmax(200px, 2fr) 80px 80px 96px 36px"
const MIN_WIDTH = 880

interface CaseTypesTableProps {
  caseTypes: CaseTypeReadMinimal[]
  onEdit: (caseType: CaseTypeReadMinimal) => void
  onDuplicate: (caseType: CaseTypeReadMinimal) => void
  onDelete: (caseType: CaseTypeReadMinimal) => void
}

/** Flat case types table with a header row, laid out like the cases column view. */
export function CaseTypesTable({
  caseTypes,
  onEdit,
  onDuplicate,
  onDelete,
}: CaseTypesTableProps) {
  return (
    <ScrollArea className="h-full" role="grid" aria-label="Case types">
      <div style={{ minWidth: MIN_WIDTH }}>
        <div
          role="row"
          className="sticky top-0 z-10 grid items-center border-b bg-background pl-3 pr-3 text-xs font-medium text-muted-foreground"
          style={{
            gridTemplateColumns: GRID_TEMPLATE_COLUMNS,
            height: HEADER_HEIGHT,
          }}
        >
          <div role="columnheader" className="truncate pr-3">
            Name
          </div>
          <div role="columnheader" className="truncate pr-3">
            Reference
          </div>
          <div role="columnheader" className="truncate pr-3">
            Description
          </div>
          <div role="columnheader" className="truncate pr-3">
            Version
          </div>
          <div role="columnheader" className="truncate pr-3">
            Cases
          </div>
          <div role="columnheader" className="truncate pr-3">
            Updated
          </div>
          <div role="columnheader" aria-label="Actions" />
        </div>
        {caseTypes.map((caseType) => (
          <div
            key={caseType.ref}
            role="row"
            className="grid w-full items-center border-b border-border/50 pl-3 pr-3 hover:bg-muted/50"
            style={{ gridTemplateColumns: GRID_TEMPLATE_COLUMNS }}
          >
            <button
              type="button"
              onClick={() => onEdit(caseType)}
              className="col-[1/-2] grid items-center bg-transparent py-1.5 text-left text-xs"
              style={{ gridTemplateColumns: "subgrid" }}
            >
              <span className="flex min-w-0 items-center gap-1.5 pr-3">
                <CaseTypeIcon caseType={caseType} />
                <span className="truncate">{caseType.name}</span>
              </span>
              <span className="truncate pr-3 font-mono text-muted-foreground">
                {caseType.ref}
              </span>
              <span className="truncate pr-3 text-muted-foreground">
                {caseType.description}
              </span>
              <span className="truncate pr-3 text-muted-foreground">
                v{caseType.version}
              </span>
              <span className="truncate pr-3 text-muted-foreground">
                {caseType.case_count ?? 0}
              </span>
              <span className="truncate pr-3 text-muted-foreground">
                {caseType.updated_at
                  ? shortTimeAgo(new Date(caseType.updated_at))
                  : null}
              </span>
            </button>
            <div role="gridcell" className="flex justify-end">
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="ghost"
                    className="size-6 p-0"
                    aria-label={`Actions for ${caseType.name}`}
                  >
                    <DotsHorizontalIcon className="size-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  <DropdownMenuItem
                    onClick={() => navigator.clipboard.writeText(caseType.ref)}
                  >
                    <CopyIcon className="mr-2 size-3" />
                    Copy reference
                  </DropdownMenuItem>
                  <DropdownMenuItem onClick={() => onEdit(caseType)}>
                    <PencilIcon className="mr-2 size-3" />
                    Edit case type
                  </DropdownMenuItem>
                  <DropdownMenuItem onClick={() => onDuplicate(caseType)}>
                    <CopyPlusIcon className="mr-2 size-3" />
                    Duplicate case type
                  </DropdownMenuItem>
                  <DropdownMenuItem
                    className="text-rose-500 focus:text-rose-600"
                    onClick={() => onDelete(caseType)}
                  >
                    <Trash2Icon className="mr-2 size-3" />
                    Delete case type
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          </div>
        ))}
      </div>
      <ScrollBar orientation="horizontal" />
    </ScrollArea>
  )
}
