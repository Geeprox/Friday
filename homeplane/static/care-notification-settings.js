const settingsPath = '/api/archive/care/delivery/settings';

const switches = ['enabled', 'alerts', 'daily', 'telegram_video'];
const textFields = ['slack_channel', 'wecom_group', 'telegram_chat', 'notion_data_source', 'open_url'];

export function createCareNotificationSettings(api, onSaved, alertTitles) {
  const panel = document.createElement('details');
  panel.className = 'care-notification-settings';
  panel.innerHTML = `
    <summary>通知设置</summary>
    <form class="care-notification-form" aria-label="通知设置">
      <fieldset disabled>
        <div class="care-notification-switches">
          <label><input name="enabled" type="checkbox">启用通知</label>
          <label><input name="alerts" type="checkbox">重点提醒</label>
          <label><input name="daily" type="checkbox">每日摘要</label>
        </div>
        <div class="care-notification-fields">
          <label>日报发送时间
            <input name="report_at" type="time" step="1" required>
          </label>
          <label>中断后多久提醒（秒）
            <input name="fault_after_seconds" type="number" min="1" step="1" required>
          </label>
          <label class="care-notification-address">Friday 访问地址
            <input name="open_url" type="url" autocomplete="off" spellcheck="false"
              placeholder="https://">
          </label>
        </div>
        <fieldset class="care-notification-channels">
          <legend>发送渠道</legend>
          <div class="care-notification-fields">
            <label>Slack 频道 ID
              <input name="slack_channel" type="text" maxlength="32" autocomplete="off" spellcheck="false">
            </label>
            <label>企业微信群别名
              <input name="wecom_group" type="text" maxlength="80" autocomplete="off">
            </label>
            <label>Telegram 目标频道或对话
              <input name="telegram_chat" type="text" maxlength="33" autocomplete="off" spellcheck="false">
            </label>
            <label class="care-notification-video">
              <input name="telegram_video" type="checkbox">在 Telegram 发送重点视频
            </label>
            <label>Notion 数据源 ID
              <input name="notion_data_source" type="text" maxlength="36" autocomplete="off" spellcheck="false">
            </label>
            <label>Notion 标题列
              <input name="notion_title_property" type="text" maxlength="100" autocomplete="off" required>
            </label>
          </div>
        </fieldset>
        <fieldset class="care-notification-ack">
          <legend>提示家属标记已查看</legend>
          <div class="care-notification-switches"></div>
        </fieldset>
      </fieldset>
      <div class="care-notification-actions">
        <button type="submit" disabled>保存通知设置</button>
        <button type="button" hidden>重新读取</button>
        <p class="care-feed-status" role="status"></p>
      </div>
    </form>`;

  const form = panel.querySelector('form');
  const fields = form.querySelector('fieldset');
  const save = form.querySelector('button[type="submit"]');
  const retry = form.querySelector('button[type="button"]');
  const status = form.querySelector('[role="status"]');
  const ack = form.querySelector('.care-notification-ack > div');
  const inputs = form.elements;
  const acknowledgmentInputs = [];
  for (const [kind, title] of Object.entries(alertTitles)) {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.value = kind;
    label.append(input, title);
    ack.append(label);
    acknowledgmentInputs.push(input);
  }

  let active = true;
  let loaded = false;
  let read;

  function show(config) {
    for (const name of switches) inputs.namedItem(name).checked = config[name] === true;
    for (const name of textFields) inputs.namedItem(name).value = config[name] ?? '';
    inputs.namedItem('notion_title_property').value = config.notion_title_property;
    inputs.namedItem('report_at').value = config.report_at;
    inputs.namedItem('fault_after_seconds').value = config.fault_after_seconds;
    for (const input of acknowledgmentInputs) {
      input.checked = config.request_acknowledgment.includes(input.value);
    }
  }

  async function load() {
    if (!active || loaded || read) return;
    read = new AbortController();
    retry.hidden = true;
    status.textContent = '正在读取通知设置…';
    try {
      const config = await api(settingsPath, {signal: read.signal, cache: 'no-store'});
      if (!active) return;
      show(config);
      loaded = true;
      fields.disabled = false;
      save.disabled = false;
      status.textContent = '';
    } catch {
      if (!active) return;
      retry.hidden = false;
      status.textContent = '通知设置暂不可读。';
    } finally {
      read = null;
    }
  }

  panel.addEventListener('toggle', () => { if (panel.open) void load(); });
  retry.addEventListener('click', () => void load());
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!active || !loaded || save.disabled) return;
    const options = {};
    for (const name of switches) options[name] = inputs.namedItem(name).checked;
    for (const name of textFields) options[name] = inputs.namedItem(name).value.trim() || null;
    options.notion_title_property = inputs.namedItem('notion_title_property').value.trim() || '名称';
    options.report_at = inputs.namedItem('report_at').value;
    options.fault_after_seconds = inputs.namedItem('fault_after_seconds').valueAsNumber;
    options.request_acknowledgment = acknowledgmentInputs.filter(input => input.checked).map(input => input.value);
    fields.disabled = true;
    save.disabled = true;
    status.textContent = '正在保存…';
    try {
      const config = await api(settingsPath, {method: 'PUT', body: JSON.stringify(options)});
      if (!active) return;
      show(config);
      status.textContent = config.enabled ? '已保存。' : '已暂停通知。';
      onSaved();
    } catch {
      if (active) status.textContent = '暂无法保存。请检查渠道、地址和时间。';
    } finally {
      if (active) {
        fields.disabled = false;
        save.disabled = false;
      }
    }
  });

  return {
    panel,
    dispose() {
      active = false;
      read?.abort();
    },
  };
}
