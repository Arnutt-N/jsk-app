'use client';

import React, { useMemo, useState } from 'react';
import {
  DARK_CONTRAST_PAIRS,
  LIGHT_CONTRAST_PAIRS,
  contrastRatio,
  parseColorToRgb,
  type ContrastPair,
  type RgbColor,
} from '@/lib/design/contrast-pairs';
import { cn } from '@/lib/utils';

type PaletteMode = 'light' | 'dark';

function parseBrowserColor(raw: string): RgbColor | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const rgbMatch = /^rgba?\(\s*([0-9.]+)[,\s]+([0-9.]+)[,\s]+([0-9.]+)/i.exec(trimmed);
  if (rgbMatch) {
    return {
      r: Math.round(Number(rgbMatch[1])),
      g: Math.round(Number(rgbMatch[2])),
      b: Math.round(Number(rgbMatch[3])),
    };
  }
  try {
    return parseColorToRgb(trimmed);
  } catch {
    return null;
  }
}

function measurePair(pair: ContrastPair) {
  if (typeof window === 'undefined') {
    return { ratio: null as number | null, pass: null as boolean | null };
  }
  const styles = window.getComputedStyle(document.documentElement);
  const fg = parseBrowserColor(styles.getPropertyValue(pair.fgToken));
  const bg = parseBrowserColor(styles.getPropertyValue(pair.bgToken));
  if (!fg || !bg) {
    return { ratio: null as number | null, pass: null as boolean | null };
  }
  const ratio = contrastRatio(fg, bg);
  return { ratio, pass: ratio >= pair.minRatio };
}

export function DesignInspectorClient() {
  const [mode, setMode] = useState<PaletteMode>('light');
  const pairs = mode === 'light' ? LIGHT_CONTRAST_PAIRS : DARK_CONTRAST_PAIRS;

  const rows = useMemo(
    () =>
      pairs.map((pair) => ({
        pair,
        measured: measurePair(pair),
      })),
    [pairs],
  );

  return (
    <div className="space-y-6 p-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-2xl font-bold text-text-primary">ตรวจสอบความคมชัดของสี (Design Inspector)</h1>
          <p className="text-sm text-text-secondary">
            อ้างอิงชุดสีจากไฟล์กลาง contrast-pairs.ts และวัดค่าจริงจากหน้าเว็บปัจจุบัน
          </p>
        </div>
        <div className="inline-flex rounded-lg border border-border-default bg-surface p-1">
          <button
            type="button"
            onClick={() => setMode('light')}
            aria-pressed={mode === 'light'}
            className={cn(
              'rounded-md px-3 py-1.5 text-sm font-medium transition-colors cursor-pointer',
              mode === 'light'
                ? 'bg-brand-700 text-text-inverse'
                : 'text-text-secondary hover:text-text-primary',
            )}
          >
            โหมดสว่าง ({LIGHT_CONTRAST_PAIRS.length})
          </button>
          <button
            type="button"
            onClick={() => setMode('dark')}
            aria-pressed={mode === 'dark'}
            className={cn(
              'rounded-md px-3 py-1.5 text-sm font-medium transition-colors cursor-pointer',
              mode === 'dark'
                ? 'bg-brand-700 text-text-inverse'
                : 'text-text-secondary hover:text-text-primary',
            )}
          >
            โหมดมืด ({DARK_CONTRAST_PAIRS.length})
          </button>
        </div>
      </div>

      <div className="overflow-x-auto rounded-xl border border-border-default bg-surface">
        <table className="w-full text-left text-sm">
          <thead className="border-b border-border-default bg-muted/40 text-xs font-semibold text-text-secondary">
            <tr>
              <th className="px-4 py-3">คู่สี</th>
              <th className="px-4 py-3">Foreground</th>
              <th className="px-4 py-3">Background</th>
              <th className="px-4 py-3 text-right">ค่าที่วัดได้</th>
              <th className="px-4 py-3 text-right">เกณฑ์ขั้นต่ำ</th>
              <th className="px-4 py-3 text-center">สถานะ</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border-default">
            {rows.map(({ pair, measured }) => (
              <tr key={pair.name}>
                <td className="px-4 py-3 font-medium text-text-primary">{pair.name}</td>
                <td className="px-4 py-3 font-mono text-xs text-text-secondary">{pair.fgToken}</td>
                <td className="px-4 py-3 font-mono text-xs text-text-secondary">{pair.bgToken}</td>
                <td className="px-4 py-3 text-right font-mono tabular-nums text-text-primary">
                  {measured.ratio === null ? '-' : `${measured.ratio.toFixed(2)}:1`}
                </td>
                <td className="px-4 py-3 text-right font-mono tabular-nums text-text-secondary">
                  {pair.minRatio.toFixed(1)}:1
                </td>
                <td className="px-4 py-3 text-center">
                  {measured.pass === null ? (
                    <span className="text-xs text-text-tertiary">รอค่าสีจริง</span>
                  ) : measured.pass ? (
                    <span className="rounded-full border border-success/40 bg-success-light/20 px-2 py-0.5 text-xs font-medium text-success-text">
                      ผ่าน
                    </span>
                  ) : (
                    <span className="rounded-full border border-danger/40 bg-danger-light/20 px-2 py-0.5 text-xs font-medium text-danger-text">
                      ไม่ผ่าน
                    </span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default DesignInspectorClient;
