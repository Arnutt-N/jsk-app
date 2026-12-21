'use client';

import React from 'react';
import { AlertCircle } from 'lucide-react';

export interface ChartDataTableProps {
  caption: string;
  columns: string[];
  rows: Array<Array<string | number | null | undefined>>;
}

export function ChartDataTable({ caption, columns, rows }: ChartDataTableProps) {
  return (
    <table className="sr-only">
      <caption>{caption}</caption>
      <thead>
        <tr>
          {columns.map((col) => (
            <th key={col} scope="col">
              {col}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((row, rowIndex) => (
          <tr key={`${caption}-${rowIndex}`}>
            {row.map((cell, cellIndex) => (
              <td key={`${caption}-${rowIndex}-${cellIndex}`}>
                {cell ?? '-'}
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export interface MissingDaysNoticeProps {
  missingDays: string[];
}

export function MissingDaysNotice({ missingDays }: MissingDaysNoticeProps) {
  if (missingDays.length === 0) return null;

  const preview = missingDays.slice(0, 5).join(', ');
  const extraCount = missingDays.length - 5;

  return (
    <div
      role="status"
      className="mb-3 flex items-start gap-2 rounded-lg border border-warning/40 bg-warning-light/20 px-3 py-2 text-xs text-warning-text"
    >
      <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-warning-dark" aria-hidden="true" />
      <span>
        ไม่พบข้อมูล {missingDays.length} วันในช่วงที่เลือก ({preview}
        {extraCount > 0 ? ` และอีก ${extraCount} วัน` : ''})
      </span>
    </div>
  );
}
