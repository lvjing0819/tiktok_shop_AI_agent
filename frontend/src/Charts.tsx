import { DeltaPair, type MetricComparison } from "./MetricGuide";
import { useState } from "react";
export function OrderChart({
  orders, comparisonDays,
}: {
  comparisonDays?: ({date:string;count:number}&MetricComparison)[];
  orders: { create_time?: number | null }[];
}) {
  const [hover, setHover] = useState<number | null>(null);
  const today = new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 10);
  const end = Date.parse(today + "T00:00:00+08:00");
  const days = Array.from({ length: 7 }, (_, i) => {
    const start = end - (6 - i) * 86400000;
    return {
      label: new Date(start + 8 * 3600000)
        .toISOString()
        .slice(5, 10)
        .replace("-", "/"),
      count: orders.filter(
        (o) =>
          o.create_time != null &&
          o.create_time * 1000 >= start &&
          o.create_time * 1000 < start + 86400000,
      ).length,
    };
  });
  const max = Math.max(...days.map((d) => d.count), 1),
    ceil = Math.max(4, Math.ceil(max / 4) * 4),
    width = 720,
    height = 210,
    left = 34,
    right = 12,
    top = 18,
    bottom = 30,
    cw = width - left - right,
    ch = height - top - bottom;
  const x = (i: number) => left + ((i + 0.5) * cw) / 7,
    y = (n: number) => top + ch * (1 - n / ceil);
  const line = days
    .map((d, i) => `${i === 0 ? "M" : "L"} ${x(i)} ${y(d.count)}`)
    .join(" ");
  return (
    <div className="order-chart">
      <svg
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label={
          "近7天已保存订单创建日期分布：" +
          days.map((d) => d.label + " " + d.count + "笔").join("，")
        }
      >
        <defs>
          <linearGradient id="order-area" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--ab-accent)" stopOpacity=".15" />
            <stop offset="100%" stopColor="var(--ab-accent)" stopOpacity=".01" />
          </linearGradient>
        </defs>
        {[0, 1, 2, 3, 4].map((i) => (
          <g key={i}>
            <line
              x1={left}
              x2={width - right}
              y1={y((i * ceil) / 4)}
              y2={y((i * ceil) / 4)}
              stroke="var(--ab-line)"
              strokeDasharray={i ? "3 4" : undefined}
            />
            <text
              x={left - 12}
              y={y((i * ceil) / 4) + 4}
              textAnchor="end"
              fill="var(--ab-muted)"
              fontSize="10"
            >
              {(i * ceil) / 4}
            </text>
          </g>
        ))}
        <path
          d={`${line} L ${x(6)} ${y(0)} L ${x(0)} ${y(0)} Z`}
          fill="url(#order-area)"
        />
        <path
          d={line}
          fill="none"
          stroke="var(--ab-accent)"
          strokeWidth="2.5"
          strokeLinejoin="round"
        />
        {days.map((d, i) => (
          <g
            key={i}
            onMouseEnter={() => setHover(i)}
            onMouseLeave={() => setHover(null)}
          >
            <rect
              x={left + (i * cw) / 7}
              width={cw / 7}
              y={0}
              height={height}
              fill="transparent"
            />
            <circle
              cx={x(i)}
              cy={y(d.count)}
              r={hover === i ? 5 : 3.5}
              fill="var(--ab-bg)"
              stroke="var(--ab-accent)"
              strokeWidth="2"
            />
            <text
              x={x(i)}
              y={height - 8}
              textAnchor="middle"
              fill="var(--ab-muted)"
              fontSize="10"
            >
              {d.label}
            </text>
            {hover === i && (
              <g>
                <rect
                  x={Math.min(x(i) - 30, width - 74)}
                  y={Math.max(y(d.count) - 34, 0)}
                  width="64"
                  height="25"
                  rx="5"
                  fill="var(--ab-surface-raised)"
                />
                <text
                  x={Math.min(x(i) + 2, width - 42)}
                  y={Math.max(y(d.count) - 17, 17)}
                  fill="var(--ab-text)"
                  fontSize="11"
                  textAnchor="middle"
                >
                  {d.count} 笔
                </text>
              </g>
            )}
          </g>
        ))}
      </svg>
      <details className="page-metric-guide"><summary>每日数量与环比、同比 ⓘ</summary><p>本图固定近7天、北京时间，沿用店铺、订单状态和订单号筛选。每日环比比较上周同一日，同比比较去年同日；未同步完整时不计算涨跌。</p><div className="table-scroll"><table><thead><tr><th>创建日期</th><th>订单数</th><th>环比 / 同比</th></tr></thead><tbody>{comparisonDays?.map(day=><tr key={day.date}><td>{day.date}</td><td>{day.count}</td><td><DeltaPair comparison={day}/></td></tr>)}</tbody></table></div></details>
    </div>
  );
}
