import type { ReviewBrief, CompletionReview as Review, Run } from './types';
import { Icon, formatTime } from './ui';

export const reviewLabels: Record<string, string> = {
  passed: '审核通过', not_met: '目标未完成', insufficient_evidence: '证据不足',
  unavailable: '审核未完成', pending: '等待执行结束',
};

export function ReviewBadge({ review }: { review?: Review }) {
  const tone = review?.verdict === 'passed' ? 'green' : review?.verdict === 'not_met' ? 'red' : review ? 'amber' : 'neutral';
  return <span className={'status-badge ' + tone}>{review ? reviewLabels[review.verdict] || '待核实' : '未审核'}</span>;
}

export default function CompletionReview({ brief, review, status, task, busy, onStart }: {
  brief?: ReviewBrief; review?: Review; status: string; task: Run;
  busy: boolean; onStart: () => void;
}) {
  const request=task.manual_review_request;
  const running=request?.status==='queued'||request?.status==='running';
  const currentGoals=brief?.criteria || task.plan.steps.map(s=>({id:s.id,goal:s.goal,description:s.success_criteria}));
  const historical=!brief || brief.origin==='manual_existing_task';
  return <section className="completion-review-panel" aria-label="审核 Agent 结果">
    <div className="panel-heading">
      <div className="review-heading"><Icon name="check" size={17}/><h2>审核 Agent</h2></div>
      <div className="review-header-actions">
        <button type="button" className="secondary review-start" disabled={busy||running||!task.state_version||task.archived}
          onClick={onStart}>{running?'审核中…':review?'重新审核':'开始审核'}</button>
        {running?<span className="status-badge blue">审核中</span>:<ReviewBadge review={review}/>}
      </div>
    </div>
    <p className="field-hint">自动审核之外，也可手动查验已有结果；不会重新执行任务或发送业务请求。</p>
    <section className="review-task-context" aria-label="任务背景、任务描述和任务目标">
      <dl>
        <dt>任务背景</dt><dd>{brief?.background || task.question || '原任务未提供背景。'}</dd>
        <dt>任务描述</dt><dd>{brief?.description || task.plan.title}</dd>
        <dt>任务目标</dt><dd>{currentGoals.length>0?<ol>{currentGoals.map(c=><li key={c.id}>
          {c.goal && <strong>{c.goal}</strong>}<span>{c.description}</span>
        </li>)}</ol>:<span>尚未形成明确的执行目标，请先补充任务要求。</span>}</dd>
      </dl>
      <p className="review-context-origin">{historical?(brief?'手动审核单 · 依据原任务与计划 · 生成于 '+formatTime(brief.created_at):'来源：原任务与当前计划。尚无执行前审核单。'):'执行前审核单 · 版本 '+brief.revision+' · '+formatTime(brief.created_at)}</p>
    </section>
    {running && <p className="review-progress" role="status">审核已提交，正在查验现有交付数据和接口证据，结果会自动更新。</p>}
    {request?.status==='stale' && <p className="review-progress" role="status">审核期间任务版本或结果发生变化，本次旧结论未应用，请重新审核。</p>}
    <div className="review-conclusion" role="status">
      <strong>审核结论</strong>
      <p>{review?.summary || (status === 'reviewing' ? '正在对照目标查验实际交付，审核结束后在这里展示结果。' : status === 'waiting_result' ? '后台任务尚未结束，等待实际结果后再审核。' : '该任务尚无审核结果，可点击“开始审核”查验现有结果。')}</p>
    </div>
    {Boolean(review?.checks?.length) && <div className="table-scroll review-checks"><table>
      <thead><tr><th>任务目标</th><th>查验结果与依据</th><th>结论</th></tr></thead>
      <tbody>{review!.checks.map(c => <tr key={c.criterion_id}>
        <td>{brief?.criteria.find(b => b.id === c.criterion_id)?.description || c.criterion_id}</td>
        <td><p>{c.reason}</p>{c.evidence_refs.length > 0 && <small>来源：{c.evidence_refs.join('、')}</small>}</td>
        <td><span className={'status-badge ' + (c.verdict === 'passed' ? 'green' : c.verdict === 'not_met' ? 'red' : 'amber')}>{reviewLabels[c.verdict] || '待核实'}</span></td>
      </tr>)}</tbody>
    </table></div>}
    {review && <p className="review-stamp">审核时间 {formatTime(review.created_at)} · 审核版本 {review.version}</p>}
  </section>;
}
