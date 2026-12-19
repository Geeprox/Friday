import {isSafetyOutputTest, safetyEventTitle} from './safety-event-labels.js';
import {mountCareDaily} from './care-daily.js';
import {createCarePlayer} from './care-video.js';
import {createCareNotificationSettings} from './care-notification-settings.js';

const timestamp = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit',
});
const gapTimestamp = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit',
});
const reviewLabels = {acknowledged: '已查看', false_alarm: '已标记误报'};
const archiveTitles = {
  fall: '疑似跌倒', possible_fall: '疑似跌落', rapid_movement: '快速搬动待核对', face_obscured: '面部遮挡待核对',
  mouth_nose_covered: '宝宝口鼻疑似被盖住', unidentified_item_added: '喂养容器疑似加入不明物品',
};
const archiveStates = {
  archive_recording_clock_unreviewed: '录像时间尚未校对',
  archive_capture_mapping_required: '镜头尚未关联录像目录',
  archive_capture_mapping_changed: '镜头与录像关联已变更',
  archive_mount_required: '等候录像源上线',
  archive_unavailable: '暂时无法读取录像源',
  archive_overlapping_segments_ambiguous: '录像段重叠，待核对时间',
  archive_source_segment_expired: '录像源已滚动覆盖',
  event_source_unverified: '未记录镜头来源',
};
const saveErrors = {
  care_target_absolute_path_required: '请填写已挂载目录的完整路径。',
  care_target_inside_rolling_archive: '请选择独立于米家滚动录像的目录。',
  care_target_unavailable: '归档目录暂未挂载。',
};

function el(tag, text, attrs = {}) {
  const node = document.createElement(tag);
  if (text !== null && text !== undefined) node.textContent = text;
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
}

function group(tag, attrs, ...children) {
  const node = el(tag, null, attrs);
  node.append(...children);
  return node;
}

function button(text, callback, attrs = {}) {
  const node = el('button', text, {type: 'button', ...attrs});
  node.addEventListener('click', callback);
  return node;
}

function cameraState(session) {
  if (!session) return {tone: 'neutral', label: '状态待核对'};
  if (session.state === 'shutter_closed') return {tone: 'neutral', label: '镜头已关闭'};
  if (session.state === 'stopped') return {tone: 'neutral', label: '感知未开启'};
  if (session.recognition === 'recovering') return {tone: 'warn', label: '感知恢复中'};
  if (session.recognition === 'running' && ['live', 'ready'].includes(session.state)) {
    const control = session.camera_control;
    if (control?.phase === 'native_held') return {tone: 'good', label: '米家转向已启用'};
    const observing = control?.phase === 'event_held' && control.view_usable && control.event_focus;
    return {tone: 'good', label: observing ? '重点观察中' : '识别中'};
  }
  if (session.preview_fresh === true) return {tone: 'warn', label: '有画面 · 感知延迟'};
  if (session.state === 'unavailable') return {tone: 'bad', label: '连接中断'};
  if (session.state === 'stale') return {tone: 'bad', label: '画面中断'};
  return {tone: 'neutral', label: '等待画面'};
}

function formattedTime(event) {
  const seconds = Number.isFinite(event.captured_at) ? event.captured_at : event.at;
  const value = new Date(seconds * 1000);
  return Number.isFinite(value.valueOf()) ? timestamp.format(value) : '发生时间待核对';
}

function careRelated(event) {
  return event && /^[a-f0-9]{32}$/.test(event.id) && !isSafetyOutputTest(event) && (
    event.kind === 'fall' || (event.kind === 'sound_review' && event.sound_kind === 'crying') ||
    (event.kind === 'visual_review' && ['prone_posture', 'rapid_movement', 'possible_fall', 'face_obscured',
      'mouth_nose_covered', 'unidentified_item_added', 'feeding', 'diaper_change', 'soothing'].includes(event.visual_kind))
  );
}

function groupByIncident(records, identifier) {
  const incidents = new Map();
  for (const record of records) {
    const primary = record.care_group?.id || identifier(record);
    if (!incidents.has(primary)) incidents.set(primary, []);
    const views = incidents.get(primary);
    if (identifier(record) === primary) views.unshift(record);
    else views.push(record);
  }
  return [...incidents.values()];
}

export function mountCareWorkbench(container, {api, go, readOnly = false}) {
  let active = true;
  let read = null;
  let cameras = null;
  let events = null;
  let selectedId = null;
  let renderedCameras = '';
  let renderedEvents = '';
  let renderedArchive = '';

  const coverageMessage = el('p', '正在读取镜头状态…', {class: 'care-feed-status', role: 'status'});
  const cameraList = el('ul', null, {class: 'care-camera-list'});
  const coverage = group('section', {class: 'care-coverage', 'aria-labelledby': 'care-coverage-title'},
    group('div', {class: 'care-heading'},
      el('h2', '镜头状态', {id: 'care-coverage-title'}),
      button('查看摄像头', () => go('Cameras'), {class: 'care-link'})),
    coverageMessage, cameraList);

  const historyMessage = el('p', '正在读取记录…', {class: 'care-feed-status', role: 'status'});
  const eventList = el('ol', null, {class: 'care-event-list'});
  const detail = el('section', null, {class: 'care-detail', 'aria-label': '选中记录', hidden: ''});
  const history = group('section', {class: 'care-history', 'aria-labelledby': 'care-history-title'},
    group('div', {class: 'care-heading'},
      el('h2', '近期看护记录', {id: 'care-history-title'}),
      button('家中提醒', () => go('Safety'), {class: 'care-link'})),
    historyMessage, group('div', {class: 'care-records'}, eventList, detail));
  const archiveMessage = el('p', '正在读取原片…', {class: 'care-feed-status', role: 'status'});
  const archiveList = el('ol', null, {class: 'care-originals-list'});
  const player = el('video', null, {
    class: 'care-original-video', controls: '', playsinline: '', preload: 'none', hidden: '',
    'aria-label': '重点事件片段',
  });
  const playbackStatus = el('p', null, {class: 'care-feed-status', role: 'status', hidden: ''});
  const playback = createCarePlayer(player, playbackStatus);
  const destination = el('input', null, {type: 'text', id: 'care-original-destination', spellcheck: 'false',
    autocomplete: 'off', placeholder: '/Volumes/家庭资料/看护'});
  const save = el('button', '保存目录', {type: 'submit'});
  const saveState = el('p', null, {class: 'care-feed-status', role: 'status'});
  const archiveForm = group('form', {class: 'care-original-form'},
    el('label', '永久归档目录', {for: 'care-original-destination'}), destination, save, saveState);
  const archiveOptions = group('details', {}, el('summary', '归档设置'),
    el('p', '填写独立 NAS 目录。清空路径后保存可暂停自动归档。', {class: 'care-feed-status'}), archiveForm);
  const originals = group('section', {class: 'care-originals', 'aria-labelledby': 'care-originals-title'},
    el('h2', '重点原片', {id: 'care-originals-title'}), archiveMessage, archiveList, playbackStatus, player);
  if (!readOnly) originals.append(archiveOptions);
  const root = group('div', {class: 'care-workbench'}, coverage);
  container.append(root);
  const disposeDaily = mountCareDaily(root, {api, go, readOnly});
  const deliveryStatus = el('p', null, {class: 'care-feed-status', role: 'status', hidden: ''});
  const notifications = readOnly ? null : createCareNotificationSettings(api, () => void refresh(), archiveTitles);
  root.append(notifications ? group('section', {}, deliveryStatus, notifications.panel) : deliveryStatus,
    history, originals);

  let destinationEdited = false;
  destination.addEventListener('input', () => { destinationEdited = true; });
  archiveForm.addEventListener('submit', async event => {
    event.preventDefault();
    save.disabled = true;
    saveState.textContent = '正在保存…';
    try {
      const value = await api('/api/archive/care/target', {
        method: 'PUT', body: JSON.stringify({path: destination.value.trim() || null}),
      });
      if (active) {
        destinationEdited = false;
        saveState.textContent = '已保存。';
        renderArchive({status: 'fulfilled', value});
      }
    } catch (error) {
      if (active) saveState.textContent = saveErrors[error.code] || '归档目录暂无法保存。';
    } finally {
      save.disabled = false;
    }
  });

  function renderCameras(inventory, status) {
    const inventoryFresh = inventory.status === 'fulfilled' && Array.isArray(inventory.value?.cameras);
    if (inventoryFresh) cameras = inventory.value.cameras;
    const statusFresh = status.status === 'fulfilled' && status.value && status.value.state !== 'unavailable';
    const sessions = statusFresh ? status.value.camera_sessions ?? [] : [];
    const items = (cameras ?? []).map(camera => ({
      name: camera.name || camera.room || '摄像头',
      room: camera.room && camera.room !== camera.name ? camera.room : '',
      ...cameraState(sessions.find(session => session.camera === camera.id)),
    }));
    let statusText = '镜头清单暂不可用。';
    if (inventoryFresh && !cameras.length) statusText = '尚未接入摄像头。';
    else if (inventoryFresh && !statusFresh) statusText = '实时状态暂不可用。';
    else if (inventoryFresh) {
      const live = items.filter(item => item.tone === 'good').length;
      statusText = live + ' / ' + items.length + ' 路正在识别';
    } else if (cameras) statusText = '镜头清单暂未刷新。';
    if (coverageMessage.textContent !== statusText) coverageMessage.textContent = statusText;
    const fingerprint = JSON.stringify(items);
    if (fingerprint === renderedCameras) return;
    renderedCameras = fingerprint;
    cameraList.replaceChildren(...items.map(item => {
      const name = group('div', {class: 'care-camera-name'}, el('strong', item.name));
      if (item.room) name.append(el('span', item.room, {class: 'caption'}));
      return group('li', {class: 'care-camera'}, name,
        el('span', item.label, {class: 'care-camera-status', 'data-tone': item.tone}));
    }));
  }

  function showEvent({fromSelection = false} = {}) {
    const current = events?.find(event => event.id === selectedId);
    for (const row of eventList.querySelectorAll('[data-event-id]')) {
      row.setAttribute('aria-current', String(row.dataset.eventId === selectedId));
    }
    detail.hidden = !current;
    if (!current) {
      detail.replaceChildren();
      return;
    }
    const title = safetyEventTitle(current, {includePerson: false});
    const frame = current.frames?.find(item => Number.isSafeInteger(item.ordinal) && item.ordinal >= 0);
    const open = button('查看事件详情', () => go('Safety', {eventId: current.id}), {class: 'primary'});
    const heading = el('h3', title, {tabindex: '-1'});
    const body = group('div', {class: 'care-detail-body'},
      el('p', formattedTime(current), {class: 'caption'}), heading,
      el('p', [current.camera_name, reviewLabels[current.review] ?? '待复核', current.simulated ? '模拟记录' : null].filter(Boolean).join(' · '),
        {class: 'care-observation'}), open);
    for (const view of current.views) {
      body.append(button('查看 ' + (view.camera_name || '其他视角'),
        () => go('Safety', {eventId: view.id}), {class: 'care-link'}));
    }
    const media = frame ? el('img', null, {
      class: 'care-event-image', alt: title + '关键帧', loading: 'lazy',
      src: '/api/embodied/safety/events/' + current.id + '/frames/' + frame.ordinal,
    }) : el('div', '这条记录暂无关键帧', {class: 'care-no-frame'});
    if (frame) media.addEventListener('error', () => {
      if (media.isConnected) media.replaceWith(el('div', '关键帧暂不可用', {class: 'care-no-frame'}));
    }, {once: true});
    detail.replaceChildren(media, body);
    if (fromSelection && globalThis.matchMedia('(max-width: 760px)').matches) {
      heading.focus({preventScroll: true});
      detail.scrollIntoView({block: 'start'});
    }
  }

  function renderEvents(report) {
    if (report.status !== 'fulfilled' || !Array.isArray(report.value?.events)) {
      historyMessage.textContent = events ? '暂未刷新，显示上次读取的记录。' : '看护记录暂不可用。';
      historyMessage.hidden = false;
      return;
    }
    events = groupByIncident(report.value.events.filter(careRelated), event => event.id)
      .map(([primary, ...views]) => ({...primary, views}));
    historyMessage.hidden = events.length > 0;
    if (!events.length) historyMessage.textContent = '暂无相关记录。';
    const fingerprint = JSON.stringify(events);
    if (fingerprint === renderedEvents) return;
    renderedEvents = fingerprint;
    if (!events.some(event => event.id === selectedId)) selectedId = events[0]?.id ?? null;
    eventList.replaceChildren(...events.map(event => {
      const row = group('button', {type: 'button', class: 'care-event-button', 'data-event-id': event.id},
        el('time', formattedTime(event)),
        el('strong', safetyEventTitle(event, {includePerson: false})),
        el('span', (event.camera_name || '镜头待核对') +
          (event.views.length ? ' · 共 ' + (event.views.length + 1) + ' 个视角' : ''), {class: 'caption'}));
      row.addEventListener('click', () => {
        if (event.id !== selectedId) {
          selectedId = event.id;
          showEvent({fromSelection: true});
        }
      });
      return group('li', {}, row);
    }));
    showEvent();
  }

  function renderArchive(report) {
    if (report.status !== 'fulfilled' || !Array.isArray(report.value?.events)) {
      archiveMessage.textContent = '归档状态暂未刷新。';
      return;
    }
    const value = report.value;
    if (!destinationEdited) destination.value = value.destination || '';
    if (!value.destination) archiveMessage.textContent = '自动归档未开启。';
    else if (!value.worker_running) archiveMessage.textContent = '已配置目录，归档任务未运行。';
    else if (value.worker_errors?.length) archiveMessage.textContent = '归档遇到故障，正在重试。';
    else archiveMessage.textContent = value.events.length ? '自动留档已开启。' : '暂无重点原片。';
    const fingerprint = JSON.stringify(value.events);
    if (fingerprint === renderedArchive) return;
    renderedArchive = fingerprint;
    archiveList.replaceChildren(...groupByIncident(value.events, record => record.event_id).map(views => {
      const primary = views[0];
      const label = archiveTitles[primary.kind] || '看护事件';
      const occurred = primary.care_group ? new Date(primary.care_group.captured * 1000) : new Date(primary.captured_at);
      const when = Number.isFinite(occurred.valueOf()) ? timestamp.format(occurred) : '时间待核对';
      const heading = group('div', {class: 'care-original-meta'}, el('time', when), el('strong', label));
      if (views.length > 1) heading.append(el('span', views.length + ' 个视角', {class: 'caption'}));
      return group('li', {}, heading, ...views.map(originalView));
    }));
  }

  function originalView(record) {
    const parts = record.segments.map((part, i) => {
      const description = part.saved_to_nas ? '已归档至 NAS'
        : part.publish_error ? '本机已保存，NAS 重试中' : '本机已保存';
      const name = record.segments.length > 1 ? '播放片段 ' + (i + 1) : '播放片段';
      const open = button(name, () => void playback.play(part, (record.camera_name || '重点事件') + '片段'),
        {class: 'care-link'});
      return group('div', {class: 'care-original-part'}, open,
        el('span', description, {class: 'caption'}),
        el('a', '下载原片', {href: part.media_url, download: ''}));
    });
    const summary = group('div', {class: 'care-original-meta'},
      el('span', record.camera_name || '镜头待核对', {class: 'caption'}));
    if (record.gaps.length) {
      const gaps = record.gaps.map(gap => {
        const end = new Date(gap.end);
        const start = new Date(gap.start);
        return gapTimestamp.formatRange(start, end);
      });
      summary.append(el('p', (archiveStates[record.source_state] || '原片待补') + ' · ' + gaps.join('、'), {class: 'caption'}));
    }
    return group('div', {class: 'care-original-view', 'data-original-event': record.event_id}, summary, ...parts);
  }

  function renderDelivery(report) {
    const value = report.status === 'fulfilled' && report.value;
    const names = {slack: 'Slack', wecom: '企业微信', telegram: 'Telegram',
      telegram_video: 'Telegram 视频', notion: 'Notion 目录'};
    const displayed = value?.channels ?? (value?.transport ? [value] : []);
    const labels = displayed.flatMap(channel => {
      const name = names[channel.transport];
      if (!name) return [];
      if (channel.problem?.endsWith('_credential_missing')) return [name + ' 等待配置凭据。'];
      if (channel.uncertain) return [name + ' 有 ' + channel.uncertain + ' 条送达待确认的消息，正在重试。'];
      if (channel.problem) return [name + ' 暂未送达，正在重试。'];
      if (channel.pending) return [name + ' 待发送 ' + channel.pending + ' 条。'];
      if (channel.running && channel.last_sent) return [name + ' 最近发送 ' + timestamp.format(channel.last_sent * 1000) + '。'];
      return [];
    });
    if (!labels.length && value?.state === 'unavailable') labels.push('看护通知设置暂不可用。');
    const label = labels.join(' ');
    if (deliveryStatus.textContent !== label) deliveryStatus.textContent = label;
    deliveryStatus.hidden = !label;
  }

  function refresh() {
    if (!active) return;
    if (read) return read.promise;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 6500);
    const options = {signal: controller.signal, cache: 'no-store'};
    const readFeed = path => api(path, options).then(
      value => ({status: 'fulfilled', value}), reason => ({status: 'rejected', reason}),
    );
    const render = callback => result => { if (active) callback(result); };
    const promise = Promise.allSettled([
      Promise.all([readFeed('/api/embodied/cameras'), readFeed('/api/embodied/status')])
        .then(render(([inventory, status]) => renderCameras(inventory, status))),
      readFeed('/api/embodied/safety/events').then(render(renderEvents)),
      readFeed('/api/archive/care').then(render(renderArchive)),
      readFeed('/api/archive/care/delivery').then(render(renderDelivery)),
    ]).finally(() => {
      clearTimeout(timer);
      read = null;
    });
    read = {controller, promise};
    return promise;
  }

  const resume = () => { if (!document.hidden) void refresh(); };
  document.addEventListener?.('visibilitychange', resume);
  const interval = setInterval(resume, 8000);
  void refresh();
  return {
    refresh,
    dispose() {
      active = false;
      document.removeEventListener?.('visibilitychange', resume);
      clearInterval(interval);
      read?.controller.abort();
      disposeDaily();
      notifications?.dispose();
      playback.clear();
      root.remove();
    },
  };
}
