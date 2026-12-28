import { Component, computed, input } from '@angular/core';
import { BarChartRow } from '../../models/api.models';

interface ComputedBar extends BarChartRow {
  y: number;
  barW: number;
  subW: number;
  shortLabel: string;
}

@Component({
  selector: 'app-bar-chart',
  template: `
    @if (computedRows().length === 0) {
      <div class="empty-msg">{{ emptyMessage() }}</div>
    } @else {
      <svg [attr.viewBox]="viewBox()" class="chart-svg" role="img" [attr.aria-label]="ariaLabel()">
        @for (row of computedRows(); track row.label) {
          <g>
            <title>{{ row.label }}: {{ row.text }}</title>
            <text x="0" [attr.y]="row.y + 14" fill="#cbd5e1" font-size="11">
              {{ row.shortLabel }}
            </text>
            <rect x="134" [attr.y]="row.y + 4" width="196" height="13" rx="4" fill="#17233a" />
            @if (row.barW > 0) {
              <rect
                x="134"
                [attr.y]="row.y + 4"
                [attr.width]="row.barW"
                height="13"
                rx="4"
                [attr.fill]="row.color"
              />
            }
            @if (row.subW > 0) {
              <rect
                x="134"
                [attr.y]="row.y + 4"
                [attr.width]="row.subW"
                height="13"
                rx="4"
                fill="#22c55e"
              />
            }
            <text
              x="416"
              [attr.y]="row.y + 14"
              fill="#e2e8f0"
              font-size="11"
              font-weight="600"
              text-anchor="end"
            >
              {{ row.text }}
            </text>
          </g>
        }
      </svg>
    }
  `,
})
export class BarChartComponent {
  readonly rows = input<BarChartRow[]>([]);
  readonly emptyMessage = input<string>('No data matching current filters');
  readonly ariaLabel = input<string>('Data bar chart');

  protected readonly viewBox = computed(() => `0 0 420 ${this.rows().length * 26 + 8}`);

  protected readonly computedRows = computed<ComputedBar[]>(() => {
    const list = this.rows();
    if (!list.length) {
      return [];
    }
    const globalMax = Math.max(1, ...list.map((r) => r.total));
    const trackW = 196;
    return list.map((row, idx) => {
      const rowMax = Math.max(1, row.max ?? globalMax);
      const barW =
        row.total > 0 ? Math.max(4, Math.min(trackW, Math.round((row.total / rowMax) * trackW))) : 0;
      const subW =
        row.sub && row.sub > 0
          ? Math.max(3, Math.min(trackW, Math.round((row.sub / rowMax) * trackW)))
          : 0;
      return {
        ...row,
        y: idx * 26 + 4,
        barW,
        subW,
        shortLabel: row.label.slice(0, 19),
      };
    });
  });
}
