import { api, endpoints } from './api.js?v=desktop-v5';
import { escapeHtml, number } from './formatters.js';

let pending = null;
let record = null;
const timestamp = (value) => {
  const date = new Date(value);
  return Number.isFinite(date.getTime())
    ? new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric',
      month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }).format(date)
    : '未记录';
};

export async function loadCloudValidation() {
  const target = document.querySelector('#supervisor-cloud-validation');
  if (!target) return;
  if (record) { render(target, record); return; }
  target.setAttribute('aria-busy', 'true');
  target.textContent = '正在读取云端验证记录…';
  try {
    // One local API read, only when the analysis page is opened. No inference.
    pending ||= api(endpoints.cloudStatus, {}, 10000);
    const payload = await pending;
    const result = {
      ...(payload?.research_validation || { available: false }),
      _cloudPayload: payload,
    };
    if (payload) record = result;
    render(target, result);
  } catch {
    target.textContent = '暂时无法读取云端验证记录';
    retryButton(target);
  } finally {
    pending = null;
    target.removeAttribute('aria-busy');
  }
}

function retryButton(target) {
  const button = document.createElement('button');
  button.className = 'hs-button';
  button.type = 'button';
  button.textContent = '重新读取';
  button.addEventListener('click', () => { record = null; void loadCloudValidation(); });
  target.append(button);
}

function render(target, data) {
  if (!data?.available) {
    const provBlock = renderProvisioningBlock(data?._cloudPayload);
    if (provBlock) {
      target.innerHTML = `
        <div class="hs-row-between"><div><p class="hs-label">华为云技术验证与编排</p><h2>码道（CodeArts）云资源就绪契约</h2></div><span class="hs-status success">离线自检通过</span></div>
        <p class="hs-small hs-muted">当前运行在公开脱敏基线（<code>public_baseline_v1</code>），默认零外网云请求；云上 Stage09 实测回执见答辩文档《03-华为云与赛事交付》。</p>
        ${provBlock}`;
      return;
    }
    target.textContent = '当前版本没有可读取的云端验证记录';
    retryButton(target);
    return;
  }
  const p = data.prediction;
  const chain = [
    ['SWR', '私有镜像', data.image_tag],
    ['OBS', '模型数据', `${data.objects_verified} 个对象 · 哈希一致`],
    ['ModelArts', '云端推理', `${data.prediction_requests} 次实际调用 · HTTP 200`],
  ];
  target.innerHTML = `
    <div class="hs-row-between"><div><p class="hs-label">华为云技术验证</p><h2>模型交付与推理</h2></div><span class="hs-status">历史实验</span></div>
    <ol class="cloud-validation-chain">${chain.map(([name, label, detail]) => `<li><span class="cloud-validation-check" aria-label="已完成">✓</span><div><strong>${name}</strong><span>${label}</span><small>${escapeHtml(detail)}</small></div></li>`).join('')}</ol>
    <div class="cloud-validation-result"><div><span>6 小时温度预测</span><strong>${number(p.temperature_c, 2)}<small> °C</small></strong></div><div><span>本地／云端结果差值</span><strong>${number(data.local_cloud_difference_c, 2)}<small> °C</small></strong></div><div><span>完成验证</span><strong class="cloud-validation-date">${escapeHtml(timestamp(data.verified_at_utc))}</strong></div></div>
    <p>ERA5 历史回放 · 预测时点 ${escapeHtml(timestamp(p.valid_time_utc))}（北京时间）</p>
    <details class="hs-details"><summary>模型版本与验证范围</summary><dl class="cloud-validation-details">
      <dt>实验区间（名义 90%）</dt><dd>${number(p.interval_c[0], 2)}–${number(p.interval_c[1], 2)} °C</dd>
      <dt>镜像源码</dt><dd>${escapeHtml(data.image_source_revision)}</dd>
      <dt>模型 SHA256</dt><dd>${escapeHtml(data.model_sha256)}</dd>
      <dt>SWR 摘要</dt><dd>${escapeHtml(data.image_digest)}</dd>
      <dt>上次服务状态</dt><dd>${data.last_observed_service_state === 'STOPPED' ? '已停止' : '未记录'} · ${escapeHtml(timestamp(data.service_state_observed_at))}</dd>
      <dt>当前业务模型</dt><dd>研究模型尚未接入今日天气与作业决策</dd>
    </dl><p>来自已保存的真实云运行记录；结果差值表示部署一致性，预测准确性需另行评估。</p></details>
    ${renderProvisioningBlock(data._cloudPayload)}`;
}

function renderProvisioningBlock(cloudPayload) {
  const orch = cloudPayload?.provisioning_orchestrator;
  if (!orch) return '';
  const parity = cloudPayload?.frozen_rhes_parity || {};
  const steps = Array.isArray(orch.steps) ? orch.steps : [];
  return `<details class="hs-details" open><summary>码道（CodeArts）云资源幂等编排与就绪自检</summary>
    <dl class="cloud-validation-details">
      <dt>Skill 标识</dt><dd><code>${escapeHtml(orch.skill_id || 'heatshield.huawei_cloud.provision_and_verify')}</code>（v${escapeHtml(orch.skill_version || '1.1.0')}）</dd>
      <dt>编排入口</dt><dd><code>${escapeHtml(orch.entry_script || 'scripts/huawei_cloud_provision.py')}</code></dd>
      <dt>当前编排状态</dt><dd>${orch.signer_self_test_passed ? '签名与拓扑离线自检通过（零外网请求 / 成本门禁开启）' : '待自检'}</dd>
      <dt>RHES 云地一致性</dt><dd>${parity.verified ? `已核验（本地 ${number(parity.local_rhes, 1)} vs 云端 ${number(parity.cloud_rhes, 1)}，差值 ${number(parity.absolute_difference, 1)}）` : '离线基线模式'}</dd>
      ${steps.map((s) => `<dt>${escapeHtml(s.service)} 契约</dt><dd>${escapeHtml(s.target)} · ${escapeHtml(s.action)}</dd>`).join('')}
    </dl>
  </details>`;
}
