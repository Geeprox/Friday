import {createCarePlayer} from './care-video.js';

const reasons = {
  usable: ['可观察', 'usable'],
  adjusting: ['镜头调整中', 'limited'],
  limited: ['画面受限', 'limited'],
  view_unverified: ['视角待确认', 'limited'],
  recognition_delayed: ['识别延迟', 'delayed'],
  stream_stale: ['画面中断', 'lost'],
  stream_unavailable: ['镜头连接中断', 'lost'],
  stream_waiting: ['等待镜头画面', 'unknown'],
  policy_paused: ['感知已暂停', 'paused'],
  shutter_closed: ['镜头已关闭', 'paused'],
  worker_stopped: ['本机感知服务中断', 'lost'],
  worker_unreadable: ['镜头状态暂不可用', 'unknown'],
  unsampled: ['暂无覆盖记录', 'unknown'],
};
const interruptionTypes = {
  camera: '画面中断', recognition: '识别延迟', waiting: '等待镜头画面', unreadable: '镜头状态无法确认',
  service: '感知服务中断', service_unreadable: '感知服务状态无法确认', sampling: '镜头状态未记录',
};
const interruptionEnd = {
  recovered: '已确认恢复', paused: '暂停或关闭', source_changed: '镜头来源已更换',
  sampling_resumed: '恢复记录',
};
const interruptionTone = {recovered: 'usable', paused: 'paused', source_changed: 'paused'};
const legend = [
  ['可观察', 'usable'], ['视角受限或调整', 'limited'], ['识别延迟', 'delayed'],
  ['中断', 'lost'], ['暂停或关闭', 'paused'], ['状态未知', 'unknown'],
];
const titles = {
  fall: '疑似跌倒', possible_fall: '疑似跌落', face_obscured: '面部遮挡待核对',
  rapid_movement: '快速搬动待核对', prone_posture: '疑似趴卧', crying: '疑似哭声',
  mouth_nose_covered: '宝宝口鼻疑似被盖住', unidentified_item_added: '喂养容器疑似加入不明物品',
  feeding: '观察到喂养', diaper_change: '观察到更换尿布', soothing: '观察到安抚动作', rollover: '观察到自主翻身',
};
const reviews = {false_alarm: '已标记误报', acknowledged: '已查看'};

function node(tag, text, attrs = {}) {
  const result = document.createElement(tag);
  if (text != null) result.textContent = text;
  for (const [key, value] of Object.entries(attrs)) result.setAttribute(key, value);
  return result;
}

function group(tag, attrs, ...children) {
  const result = node(tag, null, attrs);
  result.append(...children);
  return result;
}

function elapsed(seconds) {
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor(total / 60) % 60;
  if (hours) return hours + ' 小时' + (minutes ? ' ' + minutes + ' 分钟' : '');
  if (minutes) return minutes + ' 分' + (total % 60 ? ' ' + total % 60 + ' 秒' : '钟');
  return total + ' 秒';
}

function coverageCanvas(camera, report) {
  const width = 1440;
  const canvas = node('canvas', null, {width, height: 24, class: 'care-coverage-bar', 'aria-hidden': 'true'});
  const paint = canvas.getContext('2d');
  const styles = getComputedStyle(document.documentElement);
  const length = report.through - report.start;
  if (!paint || length <= 0) return canvas;
  for (const part of camera.intervals) {
    const [, tone] = reasons[part.reason] ?? reasons.unsampled;
    paint.fillStyle = styles.getPropertyValue('--care-coverage-' + tone).trim();
    const left = Math.round((part.start - report.start) / length * width);
    const right = Math.round((part.end - report.start) / length * width);
    // 小于一个像素的缺口也可见，准确时间列在可展开的明细里。
    paint.fillRect(left, 0, Math.max(1, right - left), 24);
  }
  for (const part of camera.intervals) {
    if (part.reason === 'usable' || part.reason === 'unsampled') continue;
    if (part.end - part.start >= length / width) continue;
    const [, tone] = reasons[part.reason] ?? reasons.unsampled;
    paint.fillStyle = styles.getPropertyValue('--care-coverage-' + tone).trim();
    paint.fillRect(Math.min(width - 1, Math.floor((part.start - report.start) / length * width)), 0, 1, 24);
  }
  return canvas;
}

function coverageRow(camera, report, time) {
  const metrics = group('p', {class: 'caption care-day-metrics'},
    node('span', '有画面 ' + elapsed(camera.feed_seconds)),
    node('span', '识别运行 ' + elapsed(camera.recognizing_seconds)),
    node('span', '可观察 ' + elapsed(camera.usable_seconds)));
  const issues = camera.intervals.filter(part => part.reason !== 'usable' &&
    !(report.through < report.end && part.reason === 'unsampled' && part.end === report.through &&
      part.end - part.start <= report.sample_interval_seconds));
  const coverageKey = 'camera-' + camera.id + '-' + (camera.registered_at ?? '');
  const review = group('details', {class: 'care-day-faults', 'data-coverage-key': coverageKey},
    node('summary', issues.length ? '查看 ' + issues.length + ' 段明细' : '查看覆盖时间'));
  const rows = (issues.length ? issues : camera.intervals).map(part => {
    const [label, tone] = reasons[part.reason] ?? reasons.unsampled;
    return group('li', {},
      node('span', time(part.start) + ' – ' + time(part.end)),
      node('strong', label, {'data-coverage-tone': tone}),
      node('span', elapsed(part.end - part.start), {class: 'caption'}));
  });
  review.append(group('ul', {}, ...rows));
  return group('li', {class: 'care-day-camera'},
    node('strong', camera.name), metrics, coverageCanvas(camera, report), review);
}

function interruptionDetails(rows, timezone) {
  const restored = rows.filter(row => row.outcome === 'recovered').length;
  const unresolved = rows.filter(row => !row.outcome).length;
  const gaps = rows.filter(row => row.type === 'sampling').length;
  const faults = rows.length - gaps;
  const summary = [];
  if (faults) summary.push(faults + ' 次中断');
  if (gaps) summary.push('覆盖记录缺口 ' + gaps + ' 次');
  if (restored) summary.push('确认恢复 ' + restored + ' 次');
  if (unresolved) summary.push('待确认 ' + unresolved + ' 次');
  const formatter = new Intl.DateTimeFormat('zh-CN', {
    timeZone: timezone, month: 'numeric', day: 'numeric',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  });
  const stamp = seconds => formatter.format(seconds * 1000);
  const items = rows.map(row => {
    const original = interruptionTypes[row.type] ?? '感知中断';
    const latest = interruptionTypes[row.latest_type] ?? original;
    const label = interruptionEnd[row.outcome] ?? '待确认恢复';
    const description = latest === original ? original : original + ' · 后续' + latest;
    const began = row.type === 'sampling' ? ' 最后一条记录' : ' 首次记录';
    return group('li', {},
      node('strong', row.name),
      node('span', description, {class: 'caption'}),
      node('span', stamp(row.started_at) + began, {class: 'caption'}),
      node('span', row.ended_at == null ? label : stamp(row.ended_at) + ' ' + label,
        {'data-coverage-tone': interruptionTone[row.outcome] ?? 'unknown'}));
  });
  return group('details', {class: 'care-day-faults care-day-interruptions', 'data-coverage-key': 'interruptions'},
    node('summary', summary.join(' · ')), group('ul', {}, ...items));
}

function areaSection(areas, report, time) {
  const labels = {sleep: '婴儿床', play: '活动区', feeding_prep: '冲奶区'};
  const rows = areas.map(area => {
    const name = labels[area.kind];
    const summary = area.visible_seconds || area.limited_seconds
      ? '可观察 ' + elapsed(area.visible_seconds) +
        (area.limited_seconds ? ' · 部分可见 ' + elapsed(area.limited_seconds) : '') +
        (area.unverified_seconds ? ' · 待确认 ' + elapsed(area.unverified_seconds) : '')
      : '暂无已确认覆盖';
    const row = group('li', {class: 'care-day-camera'}, node('strong', name),
      node('p', summary, {class: 'caption care-day-metrics'}));
    if (area.visible_seconds || area.limited_seconds) {
      row.append(coverageCanvas({...area, name}, report));
      const gaps = area.intervals.filter(part => part.reason !== 'usable');
      if (gaps.length) {
        row.append(group('details', {class: 'care-day-faults', 'data-coverage-key': 'area-' + area.kind},
          node('summary', '查看 ' + gaps.length + ' 段覆盖明细'),
          group('ul', {}, ...gaps.map(part => group('li', {},
            node('span', time(part.start) + ' – ' + time(part.end)),
            node('strong', part.reason === 'limited' ? '部分可见' : '区域待确认'))))));
      }
    }
    return row;
  });
  return group('section', {class: 'care-day-coverage', 'aria-labelledby': 'care-day-areas-title'},
    node('h3', '重点区域覆盖', {class: 'care-day-lede', id: 'care-day-areas-title'}),
    group('ul', {class: 'care-day-cameras'}, ...rows));
}

function cryRecordButton(section, identifier, label) {
  const link = node('button', label, {type: 'button', class: 'ghost'});
  link.addEventListener('click', () => {
    const card = section.parentElement?.querySelector('[data-care-event="' + CSS.escape(identifier) + '"]');
    if (card) {
      card.scrollIntoView({block: 'center'});
      card.focus({preventScroll: true});
    }
  });
  return link;
}

function cryCareEvidence(section, care, time) {
  const details = group('div', {class: 'care-cry-evidence'});
  if (care.action) {
    const action = care.action;
    const reference = {during: '声音记录开始后', after: '声音记录结束后'}[action.timing];
    const relative = reference ? reference + '约 ' + elapsed(action.delay_seconds) + '，看到' :
      '本段声音记录开始时已看到';
    const names = {feeding: '喂养', diaper_change: '更换尿布', soothing: '安抚动作'};
    const label = [relative + names[action.kind], action.camera_name].filter(Boolean).join(' · ');
    details.append(group('div', {class: 'care-cry-action'}, node('p', label),
      cryRecordButton(section, action.id, '查看照护记录')));
  } else {
    details.append(node('p', '暂未关联到画面中的照护动作。'));
  }
  const coverage = care.picture_seconds ? '哭声期间，听到哭声的镜头有约 ' + elapsed(care.picture_seconds) + ' 可用画面。' :
    '听到哭声的镜头暂无可用画面记录。';
  details.append(node('p', coverage, {class: 'caption'}));
  for (const message of care.wechat ?? []) {
    const names = {feeding: '喂养', diaper_change: '换尿布', soothing: '安抚'};
    details.append(node('p', [message.source, time(message.at) + ' 收到' + names[message.kind] + '记录']
      .filter(Boolean).join(' · '), {class: 'caption'}));
  }
  return details;
}

function crySection(timeline, time) {
  const section = group('section', {class: 'care-day-coverage', 'aria-labelledby': 'care-day-cry-title'},
    node('h3', '婴儿哭声', {class: 'care-day-lede', id: 'care-day-cry-title'}));
  if (timeline.state !== 'observed') {
    const message = timeline.state === 'no_audio' ? '当天暂无声音分析记录。' : '声音分析记录暂不可用。';
    section.append(node('p', message, {class: 'caption care-day-metrics'}));
    return section;
  }
  section.append(node('p', '当日开始 ' + timeline.started_count + ' 次 · 累计约 ' +
    elapsed(timeline.observed_seconds) + ' · 声音分析覆盖 ' + elapsed(timeline.analyzed_seconds),
  {class: 'caption care-day-metrics'}));
  if (timeline.episodes.length) {
    section.append(group('ol', {class: 'care-day-cries'}, ...timeline.episodes.map(episode => {
      const interval = (episode.began_before_day ? '前一日已开始，' : '') +
        time(episode.start) + ' – ' + time(episode.end) + (episode.continues_after_period ? ' 后仍有记录' : '');
      const row = group('li', {}, node('span', interval), node('strong', '约 ' + elapsed(episode.observed_seconds)));
      if (episode.event_id) row.append(cryRecordButton(section, episode.event_id, '查看记录'));
      if (episode.care) row.append(cryCareEvidence(section, episode.care, time));
      return row;
    })));
  }
  return section;
}

function supplementalSection(report, time) {
  const section = group('section', {class: 'care-day-coverage', 'aria-labelledby': 'care-day-supplemental-title'},
    node('h3', '微信群补充记录', {id: 'care-day-supplemental-title', class: 'care-day-lede'}));
  if (report.storage_error) section.append(node('p', '补充记录暂不可用。', {class: 'caption'}));
  const problems = {
    wechat_group_not_found: '未找到这个群',
    wechat_group_ambiguous: '检测到同名群，可填写群 ID',
    wechat_no_readable_messages: '当前没有可读的消息分片',
  };
  for (const source of report.sources) {
    const state = {
      pending: '等待首次读取',
      partial: '可读 ' + source.readable + '／' + (source.readable + source.missing) + ' 个消息分片',
      unavailable: problems[source.problem] || '读取暂不可用，稍后重试',
    }[source.state];
    if (state) section.append(node('p', source.name + ' · ' + state, {class: 'caption care-day-metrics'}));
  }
  if (report.messages.length) {
    const titles = {feeding: '喂养', diaper_change: '换尿布', soothing: '安抚'};
    section.append(group('ol', {class: 'care-day-notes'}, ...report.messages.map(message =>
      group('li', {}, node('strong', titles[message.kind] || '补充记录'), node('p', message.line),
        node('p', [message.source, message.sender, '消息于 ' + time(message.at)].filter(Boolean).join(' · '),
          {class: 'caption'})))));
  } else if (!report.storage_error) {
    section.append(node('p', '当天暂无已提取的补充记录。', {class: 'caption care-day-metrics'}));
  }
  return section;
}

function wechatOptions(api, onChange) {
  const route = '/api/archive/care/sensing/wechat';
  const groups = node('textarea', null, {id: 'care-wechat-groups', rows: '3', spellcheck: 'false',
    placeholder: '每行一个群名或群 ID'});
  const save = node('button', '保存来源', {type: 'submit', disabled: ''});
  const message = node('p', null, {class: 'care-feed-status', role: 'status'});
  const form = group('form', {class: 'care-wechat-form'},
    node('label', '从哪些微信群获取额外感知信息', {for: groups.id}), groups, save, message);
  const settings = group('details', {class: 'care-wechat-settings'}, node('summary', '额外感知来源'), form);
  let loaded = false;
  let busy = false;
  settings.addEventListener('toggle', async () => {
    if (!settings.open || loaded || busy) return;
    busy = true;
    groups.disabled = true;
    try {
      const value = await api(route, {cache: 'no-store'});
      groups.value = value.groups.join('\n');
      loaded = true;
      save.disabled = false;
      groups.disabled = false;
      message.textContent = '清空后保存可暂停读取。';
    } catch {
      message.textContent = '来源设置暂不可用。可收起后重试。';
    } finally {
      busy = false;
    }
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!loaded || save.disabled) return;
    const selected = groups.value.split(/\r?\n/).map(name => name.trim()).filter(Boolean);
    groups.disabled = save.disabled = true;
    try {
      const value = await api(route, {method: 'PUT', body: JSON.stringify({groups: selected})});
      groups.value = value.groups.join('\n');
      message.textContent = value.groups.length ? '已保存来源，等待本机读取。' : '已暂停读取。';
      onChange();
    } catch {
      message.textContent = '来源暂无法保存，输入已保留。';
    } finally {
      groups.disabled = save.disabled = false;
    }
  });
  return settings;
}

function eventCard(event, time, go, play) {
  const title = event.sustained_cry ? '疑似持续婴儿哭声' : (titles[event.kind] ?? '看护记录');
  const observed = event.rollover ?? event.routine;
  const details = group('div', {class: 'care-day-event-details'},
    node('time', observed ? time(observed.start) + ' – ' + time(observed.end) :
      time(event.captured), {class: 'caption'}),
    node('h3', title),
    node('p', [event.camera_name, reviews[event.review] ?? '待复核'].filter(Boolean).join(' · '), {class: 'caption'}));
  if (event.same_rollover_as) details.append(node('p', '同次翻身的另一视角', {class: 'caption'}));
  if (event.same_routine_as) {
    const gap = event.routine_gap_seconds;
    const text = Number.isFinite(gap) && gap > 0 ? '与前段合并计数 · 采样间隔 ' + elapsed(gap) : '同段照护的重叠观察';
    details.append(node('p', text, {class: 'caption'}));
  }
  if (event.message && event.message !== title) details.append(node('p', event.message));
  const review = event.model_review;
  if (review?.result) {
    const model = review.result.provider === 'codex_local' ? 'Codex 本机复核' : review.result.model;
    const state = {sufficient: '画面可供复核', partial: '画面部分可见', insufficient: '画面证据不足'}[review.result.visibility];
    details.append(node('p', [model, state].filter(Boolean).join(' · '), {class: 'caption'}));
    if (review.result.capture_interrupted) {
      details.append(node('p', '本次复核使用取样中断前的画面。', {class: 'caption'}));
    }
    const findings = observed ? [] : review.result.findings;
    for (const item of findings) {
      const stamps = item.frames.map(number => review.result.offsets[number - 1])
        .filter(Number.isFinite).map(offset => (offset > 0 ? '+' : '') + offset.toFixed(1) + ' 秒');
      details.append(node('p', item.note));
      if (stamps.length) details.append(node('p', '相对事件时刻 ' + stamps.join('、'), {class: 'caption'}));
    }
  }
  if (review?.state === 'pending') {
    details.append(node('p', review.problem ? '等待模型恢复后补充复核' : '模型复核中', {class: 'caption'}));
  } else if (review?.problem === 'review_extra_frames_unavailable') {
    details.append(node('p', '可用于复核的帧已全部查看。', {class: 'caption'}));
  }
  const actions = group('div', {class: 'care-day-actions'});
  for (const [i, part] of (event.original?.segments ?? []).entries()) {
    const text = event.original.segments.length > 1 ? '播放片段 ' + (i + 1) : '播放片段';
    const open = node('button', text, {type: 'button'});
    open.addEventListener('click', () => void play(part, title + '片段'));
    actions.append(group('span', {class: 'care-day-clip'}, open,
      node('a', '下载原片', {href: part.media_url, download: ''})));
  }
  if (Number.isSafeInteger(event.frame)) {
    const view = node('button', '查看事件', {type: 'button'});
    view.addEventListener('click', () => go('Safety', {eventId: event.id}));
    actions.append(view);
  }
  if (event.original?.gaps?.length) {
    details.append(node('p', '原片缺口 ' + event.original.gaps.map(gap =>
      time(Date.parse(gap.start) / 1000) + ' – ' + time(Date.parse(gap.end) / 1000)).join('、'), {class: 'caption'}));
  }
  if (actions.children.length) details.append(actions);
  if (event.views?.length) {
    details.append(group('details', {class: 'care-day-views', 'data-views-event': event.id},
      node('summary', '其他视角（' + event.views.length + '）'),
      group('ul', {class: 'care-day-events'}, ...event.views.map(view => eventCard(view, time, go, play)))));
  }
  const card = group('li', {class: 'care-day-event', 'data-care-event': event.id, tabindex: '-1'});
  if (Number.isSafeInteger(event.frame) && /^[a-f0-9]{32}$/.test(event.id)) {
    const image = node('img', null, {alt: title + '关键帧', loading: 'lazy',
      src: '/api/embodied/safety/events/' + event.id + '/frames/' + event.frame});
    image.addEventListener('error', () => image.remove(), {once: true});
    card.append(image);
  }
  card.append(details);
  return card;
}

export function mountCareDaily(container, {api, go, readOnly}) {
  let pending = null;
  let disposed = false;
  let chosen = '';
  let requestedEvent = null;
  let latest = '';
  let rendered = '';
  const day = node('input', null, {id: 'care-report-day', type: 'date'});
  const reload = node('button', '刷新', {type: 'button'});
  const status = node('p', '正在生成日报…', {class: 'care-feed-status', role: 'status'});
  const body = node('div', null, {class: 'care-day-body'});
  const player = node('video', null, {class: 'care-original-video', controls: '', playsinline: '',
    preload: 'none', hidden: '', 'aria-label': '日报片段'});
  const playbackStatus = node('p', null, {class: 'care-feed-status', role: 'status', hidden: ''});
  const {play, clear: clearPlayer} = createCarePlayer(player, playbackStatus);
  const section = group('section', {class: 'care-daily', 'aria-labelledby': 'care-daily-title'},
    group('div', {class: 'care-heading'}, node('h2', '看护日报', {id: 'care-daily-title'}),
      group('div', {class: 'care-day-picker'}, node('label', '日期', {for: day.id}), day, reload)),
    status, playbackStatus, player, body);
  if (!readOnly) section.append(wechatOptions(api, () => void refresh({replace: true})));
  container.append(section);

  function render(report) {
    const sameDay = latest === report.day;
    if (!sameDay) clearPlayer();
    const date = new Intl.DateTimeFormat('zh-CN', {
      timeZone: report.timezone, hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    });
    const time = seconds => Number.isFinite(seconds) ? date.format(seconds * 1000) : '时间待核对';
    day.value = report.day;
    day.max = report.today;
    latest = report.day;
    status.textContent = (report.through === report.end ? '全天' : '统计截至 ' + time(report.through)) + ' · ' + report.timezone;

    const cameraCount = new Set(report.cameras.map(camera => camera.id)).size;
    const summary = [cameraCount ? cameraCount + ' 路有镜头记录' : '尚未采集到这一天的镜头状态。'];
    if (report.four_way_recognizing_seconds != null) {
      summary.push('四路同时识别 ' + elapsed(report.four_way_recognizing_seconds));
    }
    if (report.four_way_seconds != null) summary.push('四路同时可观察 ' + elapsed(report.four_way_seconds));
    const heading = node('p', summary.join(' · '), {class: 'care-day-lede'});
    const chart = group('section', {class: 'care-day-coverage', 'aria-label': '镜头覆盖'}, heading);
    if (report.four_way_longest_recognition_gap_seconds > 0) {
      chart.append(node('p', '四路未同时识别的最长时段 ' + elapsed(report.four_way_longest_recognition_gap_seconds),
        {class: 'caption'}));
    }
    if (report.storage_error) chart.append(node('p', '覆盖记录写入暂有中断，正在重试。', {class: 'caption'}));
    if (report.interruptions?.length) chart.append(interruptionDetails(report.interruptions, report.timezone));
    if (report.cameras.length) {
      const key = group('ul', {class: 'care-day-legend'},
        ...legend.map(([label, tone]) => node('li', label, {'data-coverage-tone': tone})));
      const labels = group('div', {class: 'care-day-axis caption'}, node('span', time(report.start)),
        node('span', report.through === report.end ? '次日 ' + time(report.end) : time(report.through)));
      chart.append(key, labels, group('ul', {class: 'care-day-cameras'},
        ...report.cameras.map(camera => coverageRow(camera, report, time))));
    }

    const counts = Object.entries(titles).filter(([kind]) => report.counts[kind]).map(([kind, label]) =>
      node('li', label + ' ' + report.counts[kind] + (kind === 'rollover' ? ' 次' : ' 条')));
    const eventSection = group('section', {'aria-labelledby': 'care-day-events-title'},
      node('h3', '当天看护记录', {id: 'care-day-events-title'}));
    if (report.observation_state === 'unavailable') {
      eventSection.append(node('p', '观察记录暂不可用，仍可查看已保存的原片。', {class: 'care-feed-status'}));
    } else if (report.observation_state === 'simulated') {
      eventSection.append(node('p', '模拟环境没有家庭观察记录。', {class: 'care-feed-status'}));
    }
    if (counts.length) eventSection.append(group('ul', {class: 'care-day-counts'}, ...counts));
    if (report.pending_priority_reviews > 0) {
      eventSection.append(node('p', '重点观察 ' + report.pending_priority_reviews + ' 条待复核。', {class: 'care-feed-status'}));
    }
    if (report.events.length) {
      const ordered = [...report.events];
      const hasOriginal = event => Boolean(event.original || event.views?.some(view => view.original));
      ordered.sort((a, b) => Number(hasOriginal(b)) - Number(hasOriginal(a)));
      eventSection.append(group('ol', {class: 'care-day-events'},
        ...ordered.map(event => eventCard(event, time, go, play))));
    } else if (report.observation_state === 'recorded' && !report.pending_priority_reviews) {
      eventSection.append(node('p', '这段时间暂无已记录的看护候选。', {class: 'care-feed-status'}));
    }

    const expanded = new Set(Array.from(body.querySelectorAll('.care-day-faults[open]'),
      element => element.dataset.coverageKey));
    const expandedViews = new Set(Array.from(body.querySelectorAll('.care-day-views[open]'),
      element => element.dataset.viewsEvent));
    const sections = [chart];
    if (report.areas?.length && report.cameras.length) sections.push(areaSection(report.areas, report, time));
    if (report.crying_timeline && report.crying_timeline.state !== 'simulated') {
      sections.push(crySection(report.crying_timeline, time));
    }
    sections.push(eventSection);
    const supplemental = report.supplemental;
    if (supplemental && (supplemental.sources.length || supplemental.messages.length || supplemental.storage_error)) {
      sections.push(supplementalSection(supplemental, time));
    }
    body.replaceChildren(...sections);
    if (sameDay) {
      body.querySelectorAll('.care-day-faults').forEach(element => {
        if (expanded.has(element.dataset.coverageKey)) element.open = true;
      });
      body.querySelectorAll('.care-day-views').forEach(element => {
        if (expandedViews.has(element.dataset.viewsEvent)) element.open = true;
      });
    }
    if (requestedEvent) {
      const selected = body.querySelector('[data-care-event="' + requestedEvent + '"]');
      requestedEvent = null;
      if (selected) {
        const parentViews = selected.closest('.care-day-views');
        if (parentViews) parentViews.open = true;
        selected.focus({preventScroll: true});
        selected.scrollIntoView({block: 'center'});
      }
    }
  }

  async function refresh({replace = false} = {}) {
    if (disposed || (pending && !replace)) return;
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    const timeout = setTimeout(() => controller.abort(), 6500);
    try {
      const query = chosen ? '?day=' + encodeURIComponent(chosen) : '';
      const report = await api('/api/archive/care/daily' + query, {signal: controller.signal, cache: 'no-store'});
      if (disposed || pending !== controller) return;
      const fingerprint = JSON.stringify(report);
      if (fingerprint !== rendered) {
        render(report);
        rendered = fingerprint;
      }
    } catch {
      if (!disposed && pending === controller) status.textContent = latest && (!chosen || chosen === latest)
        ? '日报暂未刷新，显示上次生成的内容。' : '日报暂不可用。';
    } finally {
      clearTimeout(timeout);
      if (pending === controller) pending = null;
    }
  }

  function readLink() {
    const [path, query] = location.hash.slice(1).split('?');
    if (path !== 'care') return;
    const params = new URLSearchParams(query);
    const selected = params.get('event');
    const value = params.get('day');
    chosen = /^\d{4}-\d{2}-\d{2}$/.test(value || '') ? value : '';
    requestedEvent = /^[a-f0-9]{32}$/.test(selected || '') ? selected : null;
    if (requestedEvent) rendered = '';
    void refresh({replace: true});
  }

  day.addEventListener('change', () => {
    chosen = day.value;
    requestedEvent = null;
    if (chosen !== latest) {
      clearPlayer();
      body.replaceChildren();
      status.textContent = '正在生成日报…';
    }
    void refresh({replace: true});
  });
  reload.addEventListener('click', () => void refresh({replace: true}));
  const timer = setInterval(() => {
    if (!document.hidden && (!chosen || chosen === day.max)) void refresh();
  }, 60_000);
  readLink();
  window.addEventListener('hashchange', readLink);
  return () => {
    disposed = true;
    window.removeEventListener('hashchange', readLink);
    clearInterval(timer);
    pending?.abort();
    clearPlayer();
    section.remove();
  };
}
