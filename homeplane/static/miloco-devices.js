const base = '/api/home/miloco/devices';
const node = (tag, text, attributes = {}) => {
  const element = document.createElement(tag);
  if (text != null) element.textContent = String(text);
  for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
  return element;
};
const button = (label, run, attrs = {}) => {
  const element = node('button', label, {type: 'button', ...attrs});
  element.addEventListener('click', run);
  return element;
};
const display = value => typeof value === 'string' && value.length ? value : JSON.stringify(value) ?? '未知';
const statuses = {accepted: 'Miloco 已接受', rejected: 'Miloco 已拒绝', unknown: '执行结果未知', partial: '部分操作有回报'};
const errors = {
  miloco_source_inactive: '在连接设置里选择 Miloco 后可查看当前家庭。',
  miloco_not_configured: '请先在连接设置中配置 Miloco。',
  miloco_authorization_required: 'Miloco 登录已失效，请在连接设置中重新登录。',
  miloco_scope_changed: '当前家庭已变化，请刷新设备目录。',
  miloco_capability_changed: '设备规格已变化，请刷新后重新核对。',
  miloco_authority_required: '此项授权已变更，请刷新设备目录。',
  miloco_invalid_value: '输入值与设备规格不符。',
  miloco_read_only: '此控制台仅支持读取。',
  miloco_event_bridge_required: '当前 Miloco 尚未接入事件规格接口。'
};
function message(error) { return errors[error?.message] || '无法连接 Miloco，请检查连接后重试。'; }
async function request(path, options) {
  const response = await fetch(path, options);
  const body = JSON.parse(await response.text(), (_key, value, context) => {
    if (typeof value === 'number' && !Number.isSafeInteger(value) && context?.source &&
        /^-?\d+$/.test(context.source) && typeof JSON.rawJSON === 'function') return JSON.rawJSON(context.source);
    return value;
  });
  if (!response.ok) throw Error(body.detail);
  return body;
}
function deviceLocation() {
  const [hash, query] = location.hash.split('?');
  return hash === '#mijia' ? new URLSearchParams(query).get('device') : null;
}
function routeName(source) {
  return source === 'local_central' ? '本地中枢' : source === 'cloud' ? '米家云端' : '未知';
}
function label(spec, fallback) {
  return spec.description || spec.prop_description || spec.name || spec.type_name || fallback;
}
function inputFor(spec) {
  let field;
  let json;
  if (Array.isArray(spec.value_list) || spec.format === 'bool') {
    const choices = spec.value_list || [{value:true, description:'开启（true）'}, {value:false, description:'关闭（false）'}];
    field = node('select');
    field.append(node('option', '选择值', {value:''}));
    choices.forEach((choice, i) => {
      const option = node('option', choice.description || choice.name || display(choice.value), {value:i});
      field.append(option);
    });
    json = () => {
      if (field.value === '') throw Error();
      const value = choices[Number(field.value)].value;
      if (typeof value === 'number' && Number.isInteger(value) && !Number.isSafeInteger(value)) throw Error();
      return JSON.stringify(value);
    };
  } else if (spec.format === 'string') {
    field = node('input', null, {type:'text'});
    json = () => JSON.stringify(field.value);
  } else if (['array','struct'].includes(spec.format)) {
    field = node('textarea', null, {rows:2, placeholder: spec.format === 'array' ? '[]' : '{}'});
    json = () => {
      const raw = field.value.trim(), value = JSON.parse(raw);
      if (value === null || typeof value !== 'object' || Array.isArray(value) !== (spec.format === 'array')) throw Error();
      return raw;
    };
  } else if (spec.format === 'float' || /^(?:int|u?int(?:8|16|32|64))$/.test(spec.format)) {
    field = node('input', null, {type:'number', step:spec.value_range?.[2] ?? (spec.format === 'float' ? 'any' : 1)});
    if (spec.value_range) { field.min = spec.value_range[0]; field.max = spec.value_range[1]; }
    json = () => {
      const raw = field.value.trim();
      if (!raw || !Number.isFinite(Number(raw)) || !field.checkValidity()) throw Error();
      if (spec.format !== 'float') {
        if (!/^-?(0|[1-9]\d*)$/.test(raw) || (spec.format.startsWith('u') && raw.startsWith('-'))) throw Error();
        return raw;
      }
      return JSON.stringify(Number(raw));
    };
  } else {
    return null;
  }
  return {field, json};
}
function commandBody(scope, iid, fragments) {
  const header = JSON.stringify({scope, request_id:crypto.randomUUID()}).slice(0, -1);
  // 直接拼接已校验的 JSON 值，64 位整数在传输中保留用户输入的精度。
  return iid.startsWith('action.')
    ? header + ',"action":' + JSON.stringify(iid) + ',"params":[' + fragments.join(',') + ']}'
    : header + ',"values":{' + JSON.stringify(iid) + ':' + fragments[0] + '}}';
}
export function mountMilocoDevices(root, {go, readOnly = false, send = request} = {}) {
  const page = node('div', null, {class:'experience mijia-page'});
  root.append(page);
  let active = true, catalog = null, controller, generation = 0;
  const live = id => active && generation === id;
  function endpoint(device, resource, params = new URLSearchParams()) {
    const queryAddress = device.addressing === 'query' || device.addressable === false || resource === 'events' || resource === 'routes';
    if (queryAddress) params.set('did', device.did);
    const path = queryAddress ? '/api/home/miloco/device' : base + '/' + encodeURIComponent(device.did);
    return path + '/' + resource + (params.size ? '?' + params : '');
  }
  const link = (text, href) => node('a', text, {href, class:'mijia-link'});
  function displayName(device) {
    if (device.name && !/^(?:[a-z0-9]+[._-]){2,}[a-z0-9]+$|^[0-9a-f]{10,}$/i.test(device.name)) return device.name;
    const services = new Set(Object.values(device.spec || {}).map(item => item.service_type_name));
    const types = {light:'灯光', curtain:'窗帘', 'air-conditioner':'空调', 'occupancy-sensor':'人体存在传感器',
      'motion-sensor':'移动传感器', environment:'环境传感器', switch:'开关', router:'路由器', camera:'摄像头'};
    return Object.entries(types).find(([key]) => services.has(key))?.[1] || '未命名设备';
  }
  function list() {
    const section = node('section', null, {class:'mijia-list'});
    section.append(node('h2', catalog.home_name || '当前家庭'), node('p', catalog.devices.length + ' 台设备', {class:'muted'}));
    const search = node('input', null, {type:'search', 'aria-label':'搜索米家设备', placeholder:'搜索名称、房间或型号'});
    const rows = node('div', null, {class:'mijia-devices'});
    function filter() {
      const query = search.value.trim().toLocaleLowerCase();
      rows.replaceChildren();
      for (const device of catalog.devices) {
        if (![displayName(device), device.name, device.room, device.did, device.model].some(v => String(v ?? '').toLocaleLowerCase().includes(query))) continue;
        const entry = link(null, '#mijia?' + new URLSearchParams({device:device.did}));
        const state = device.online === true ? '在线' : device.online === false ? '离线' : '连接状态未知';
        entry.append(node('strong', displayName(device)), node('span', state, {class:'mijia-state','data-online':device.online}),
          node('small', [device.room, device.model].filter(Boolean).join(' · ')));
        entry.title = [device.name, device.room, device.model].filter(Boolean).join(' · ');
        rows.append(entry);
      }
      if (!rows.childElementCount) rows.append(node('p', catalog.devices.length ? '没有匹配的设备。' : '此家庭尚无设备。', {role:'status'}));
    }
    search.addEventListener('input', filter);
    section.append(search, rows);
    page.replaceChildren(section);
    filter();
  }
  async function detail(device, id) {
    const spec = Object.entries(device.spec);
    const readings = new Map();
    const reports = new Map();
    const awaitingReport = '本次连接尚未收到属性上报';
    const output = node('p', '', {class:'muted', role:'status'});
    const body = node('section', null, {class:'mijia-detail'});
    body.append(link('‹ 米家设备', '#mijia'), node('h2', displayName(device)),
      node('p', [device.room, device.model, 'DID ' + device.did].filter(Boolean).join(' · '), {class:'muted'}), output);
    if (readOnly) body.append(node('p', '当前控制台只读。', {class:'muted'}));
    const addressable = device.addressable !== false;
    if (!addressable) body.append(node('p', '当前中枢尚未提供此子设备的读写通道。', {role:'status'}));
    page.replaceChildren(body);
    const groups = new Map();
    for (const [iid, capability] of spec) {
      const service = iid.split('.')[1];
      if (!groups.has(service)) {
        const group = node('section', null, {class:'mijia-service'});
        group.append(node('h3', capability.service_description || capability.service_type_name || '服务 ' + service));
        groups.set(service, group); body.append(group);
      }
      const row = node('article', null, {class:'mijia-capability', 'data-iid':iid});
      const name = label(capability, iid);
      const kind = iid.startsWith('action.') ? '动作' : '属性';
      row.append(node('h4', name), node('code', iid), node('small',
        [kind, capability.format, capability.unit, capability.notify ? '支持通知' : null].filter(Boolean).join(' · ')));
      if (capability.readable) {
        const reading = node('output', addressable ? '正在读取…' : '读数未接入', {'aria-label':name + '的原始读数'});
        readings.set(iid, reading); row.append(reading);
      } else if (iid.startsWith('prop.') && capability.notify) {
        const report = node('output', awaitingReport, {'aria-label':name + '的最近上报'});
        reports.set(iid, report); row.append(report);
      }
      if (capability.writeable) {
        const form = node('form', null, {class:'mijia-form'});
        const result = node('output', '', {role:'status'});
        const inputs = [];
        const fields = iid.startsWith('action.') ? (capability.in_params || []) : [capability];
        const submit = node('button', kind === '动作' ? '执行动作' : '写入属性', {type:'submit'});
        let busy = false, supported = true;
        for (const [ix, fieldSpec] of fields.entries()) {
          const editor = inputFor(fieldSpec);
          if (!editor) { supported = false; form.append(node('span', '此能力未提供可编辑的参数格式。')); continue; }
          const fieldName = kind === '动作' ? label(fieldSpec, '参数 ' + (ix+1)) : '新值';
          const wrapper = node('label', fieldName);
          if (kind !== '动作') editor.field.setAttribute('aria-label', name + '的新值');
          wrapper.append(editor.field);
          if (Array.isArray(fieldSpec.value_range)) wrapper.append(node('small', fieldSpec.value_range[0] + ' – ' + fieldSpec.value_range[1] + '，步长 ' + fieldSpec.value_range[2]));
          form.append(wrapper); inputs.push(editor);
        }
        const grant = button('', async () => {
          if (readOnly || busy || !live(id) || (!addressable && !capability.authorized)) return;
          const enabled = !capability.authorized;
          busy = true; update();
          try {
            const res = await send(endpoint(device, 'grants/' + encodeURIComponent(iid)), {
              method:'PUT', headers:{'Content-Type':'application/json'},
              body:JSON.stringify({scope:catalog.scope, revision:capability.revision, enabled})
            });
            if (!live(id)) return;
            if (res.iid !== iid || res.revision !== capability.revision || res.enabled !== enabled) throw Error();
            capability.authorized = enabled; result.textContent = enabled ? '已授权' : '已撤销';
          } catch (error) { if (live(id)) result.textContent = message(error); }
          finally { busy = false; if (live(id)) update(); }
        });
        function update() {
          grant.textContent = capability.authorized ? '撤销授权' : '授权给 Friday';
          grant.disabled = readOnly || busy || (!addressable && !capability.authorized);
          const disabled = readOnly || busy || !addressable || !capability.authorized;
          for (const editor of inputs) editor.field.disabled = disabled;
          submit.disabled = disabled || !supported;
        }
        form.addEventListener('submit', async event => {
          event.preventDefault();
          if (submit.disabled || !live(id)) return;
          let data;
          try { data = commandBody(catalog.scope, iid, inputs.map(editor => editor.json())); }
          catch { result.textContent = '请按设备规格填写各项参数。'; return; }
          busy = true; update(); result.textContent = '正在发送…';
          try {
            const res = await send(endpoint(device, 'control'), {method:'POST', headers:{'Content-Type':'application/json'}, body:data});
            if (live(id)) {
              result.textContent = (statuses[res.status] || statuses.unknown) +
                (res.out === undefined ? '' : ' · 返回 ' + display(res.out)) +
                (res.code == null ? '' : ' · 返回码 ' + res.code) +
                (res.results || []).map(r => ' · ' + r.iid + ' ' + (statuses[r.status] || statuses.unknown) + (r.code == null ? '' : ' (' + r.code + ')')).join('');
              if (kind === '动作') {
                result.textContent += ' · 本次请求通道 ' + routeName(res.request_route);
                if (res.request_route && Number.isInteger(res.round_trip_ms)) result.textContent += ' · 往返 ' + res.round_trip_ms + ' 毫秒';
                if (res.source && !res.request_route) result.textContent += ' · SDK 来源 ' + routeName(res.source);
              }
            }
          } catch (error) { if (live(id)) result.textContent = errors[error.message] || '执行结果未知，请读取设备状态核对。'; }
          finally { busy = false; if (live(id)) update(); }
        });
        form.append(submit, grant, result); row.append(form); update();
      }
      groups.get(service).append(row);
    }
    if (!spec.length) body.append(node('p', 'Miloco 当前没有提供属性或动作。'));
    async function readProperties() {
      if (!addressable) return;
      const iids = [...readings.keys()];
      for (let i = 0; i < iids.length && live(id); i += 64) {
        const batch = iids.slice(i, i + 64);
        const query = new URLSearchParams({home_id:catalog.home_id});
        for (const iid of batch) query.append('iid', iid);
        try {
          const reply = await send(endpoint(device, 'properties', query), {signal:controller.signal});
          if (!live(id)) return;
          const values = new Map(reply.properties.map(row => [row.iid, row]));
          for (const iid of batch) {
            const row = values.get(iid);
            readings.get(iid).textContent = row?.code === 0 ? '原始值 ' + display(row.value) :
              row?.code == null ? '未收到读数' : ({ '-704010000':'米家未授权读取此属性', '-704002000':'设备未返回此属性' }[row.code] || '读取失败') + ' · 返回码 ' + row.code;
          }
        } catch (error) {
          if (!live(id)) return;
          output.textContent = message(error);
          for (const iid of batch) readings.get(iid).textContent = '读数未知';
        }
      }
    }
    async function readReports() {
      if (!reports.size) return;
      try {
        const query = new URLSearchParams({home_id:catalog.home_id, scope:catalog.scope});
        const reply = await send(endpoint(device, 'reports', query), {signal:controller.signal});
        if (!live(id)) return;
        if (reply.scope !== catalog.scope || reply.home_id !== catalog.home_id || reply.did !== device.did)
          throw Error('miloco_scope_changed');
        const values = new Map(reply.reports.map(row => [row.iid, row]));
        const sources = {iot_push:'米家推送', iot_align:'中枢对齐', iot_reconcile:'中枢核对'};
        for (const [iid, element] of reports) {
          const row = values.get(iid);
          element.textContent = row ? (sources[row.source] || '中枢上报') + ' ' + display(row.value) +
            (row.source === 'iot_push' ? ' · 中枢收到 ' : ' · 中枢记录 ') +
            new Date(row.source_reported_at).toLocaleString() : awaitingReport;
        }
      } catch (error) {
        if (!live(id)) return;
        output.textContent = message(error);
        for (const element of reports.values()) element.textContent = '上报状态未知';
      }
    }
    async function read() {
      if (!live(id) || refresh.disabled) return;
      refresh.disabled = true;
      output.textContent = '';
      try { await Promise.all([readProperties(), readReports()]); }
      finally { if (live(id)) refresh.disabled = false; }
    }
    const refresh = button('刷新读数', read);
    const events = node('details', null, {class:'mijia-events'});
    const eventBody = node('div');
    const summary = node('summary', '事件规格');
    events.append(summary,eventBody);
    body.append(events);
    let eventsPending = false, eventsLoaded = false;
    async function readEvents() {
      if (!events.open || eventsPending || eventsLoaded || !live(id)) return;
      eventsPending = true;
      eventBody.replaceChildren(node('p','正在读取事件规格…',{role:'status'}));
      try {
        const reply = await send(endpoint(device,'events',new URLSearchParams({home_id:catalog.home_id})),
          {signal:controller.signal});
        if (!live(id)) return;
        if (reply.scope !== catalog.scope || reply.did !== device.did) throw Error('miloco_scope_changed');
        eventBody.replaceChildren();
        if (!reply.events.length) eventBody.append(node('p','此设备没有公布事件规格。'));
        else if (reply.delivery === 'unavailable') eventBody.append(node('p','这台设备当前没有可用的中枢局域网事件通道。',{class:'muted'}));
        else if (reply.delivery === 'scope_disabled') eventBody.append(node('p','Miloco 已停用此设备或其中的镜头。',{class:'muted'}));
        const deliveryLabels = {local_available:'中枢局域网可用',local_requested:'已向中枢申请订阅',
                                local_report:'中枢已收到事件',local_unregistered:'本次未取得订阅'};
        for (const event of reply.events) {
          const item = node('article',null,{class:'mijia-capability'});
          item.append(node('h4',event.description || event.name),node('code',event.iid));
          for (const arg of event.arguments || []) item.append(node('small',
            [arg.name,arg.iid,arg.format,arg.unit].filter(value=>value!=null).join(' · ')));
          if (deliveryLabels[event.delivery]) item.append(node('p',deliveryLabels[event.delivery]));
          if (event.last_report) {
            const report = event.last_report;
            item.append(node('small','最近接收于 ' + new Date(report.received_at_ms).toLocaleString()));
            for (const [iid,value] of Object.entries(report.arguments)) item.append(node('p',iid + ' · ' + display(value)));
          }
          eventBody.append(item);
        }
        if (reply.events.length) eventBody.append(button('刷新事件状态', () => {eventsLoaded = false; return readEvents();}));
        eventsLoaded = true;
      } catch (error) {
        if (live(id)) eventBody.replaceChildren(node('p',message(error),{role:'status'}), button('重试',readEvents));
      } finally {eventsPending = false;}
    }
    events.addEventListener('toggle',readEvents);
    const routes = node('details', null, {class:'mijia-events'}), routeBody = node('div');
    routes.append(node('summary','本地控制与推送'),routeBody);
    body.append(routes);
    let inspecting = false;
    async function inspectRoutes() {
      if (!routes.open || inspecting || !live(id)) return;
      inspecting = true;
      routeBody.replaceChildren(node('p','正在读取中枢路由…',{role:'status'}));
      try {
        const query = new URLSearchParams({home_id:catalog.home_id,scope:catalog.scope});
        const r = await send(endpoint(device,'routes',query),{signal:controller.signal});
        if (!live(id)) return;
        if (r.scope !== catalog.scope || r.did !== device.did) throw Error('miloco_scope_changed');
        if (r.status === 'bridge_unavailable') {
          routeBody.replaceChildren(node('p','当前中枢未提供路由详情，本地控制和推送能力未知。'));
          return;
        }
        const availability = v => v === true ? '可用' : v === false ? '不可用' : '未知';
        const sub = r.subscription_state === 'none' ? '尚未登记' : routeName(r.subscription_source);
        routeBody.replaceChildren(node('p','本地控制：' + availability(r.local_control) +
          (r.local_cooldown === true ? ' · 正在冷却，SDK 暂走云端' : '')),
          node('p','本地属性推送：' + availability(r.local_push)),
          node('p','当前登记的推送通道：' + sub +
            (r.subscription_source === 'cloud' && r.cloud_push_connected === false ? ' · 云端连接已断开' : '')),
          node('p','属性读写回包未提供实际请求通道。动作通道可在执行回执中查看。',{class:'muted'}));
      } catch (error) {
        if (live(id)) routeBody.replaceChildren(node('p',message(error),{role:'status'}),button('重试',inspectRoutes));
      } finally { inspecting = false; }
    }
    routes.addEventListener('toggle',inspectRoutes);
    if ((addressable && readings.size) || reports.size) { output.before(refresh); await read(); }
  }
  async function show(force = false) {
    const id = ++generation;
    controller?.abort(); controller = new AbortController();
    if (!catalog || force) {
      page.replaceChildren(node('p', '正在读取米家设备…', {role:'status'}));
      try {
        const next = await send(base, {signal:controller.signal});
        if (!live(id)) return;
        if (catalog && next.scope !== catalog.scope && deviceLocation()) history.replaceState(null, '', '#mijia');
        catalog = next;
      } catch (error) {
        if (!live(id)) return;
        catalog = null;
        page.replaceChildren(node('p', message(error), {role:'status'}), button('连接设置', () => go('Settings')), button('重试', () => show(true)));
        return;
      }
    }
    const did = deviceLocation();
    if (!did) { list(); return; }
    const device = catalog.devices.find(item => item.did === did);
    if (!device) { page.replaceChildren(link('‹ 米家设备', '#mijia'), node('p', '当前家庭目录中没有此设备。')); return; }
    await detail(device, id);
  }
  const onRoute = () => { if (location.hash.split('?')[0] === '#mijia') void show(); };
  globalThis.addEventListener('hashchange', onRoute);
  void show();
  return {
    refresh: () => show(true),
    dispose() { active = false; controller.abort(); globalThis.removeEventListener('hashchange', onRoute); page.remove(); }
  };
}
