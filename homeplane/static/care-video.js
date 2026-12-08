export function createCarePlayer(video, status) {
  let pending = null;
  let objectUrl = null;

  function message(text) {
    status.textContent = text;
    status.hidden = !text;
  }

  function clear() {
    pending?.abort();
    pending = null;
    if (video.hasAttribute('src')) {
      video.removeAttribute('src');
      video.load();
    }
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = null;
    video.hidden = true;
    message('');
  }

  function show(url) {
    message('');
    video.hidden = false;
    video.src = url;
    video.scrollIntoView({block: 'nearest'});
    void video.play().catch(() => {});
  }

  async function play(part, title) {
    clear();
    video.setAttribute('aria-label', title);
    if (!part.preview_url) {
      show(part.media_url);
      return;
    }
    const request = new AbortController();
    pending = request;
    message('正在准备片段…');
    status.scrollIntoView({block: 'nearest'});
    try {
      const response = await fetch(part.preview_url, {signal: request.signal, mode: 'same-origin'});
      if (!response.ok) throw new Error('片段暂不可用');
      const clip = await response.blob();
      if (pending !== request) return;
      if (!clip.size || clip.type !== 'video/mp4') throw new Error('片段暂不可用');
      objectUrl = URL.createObjectURL(clip);
      show(objectUrl);
    } catch {
      if (pending === request) show(part.media_url);
    } finally {
      if (pending === request) pending = null;
    }
  }

  video.addEventListener('error', () => {
    if (video.error && video.hasAttribute('src')) message('片段暂时无法播放，可以下载原片。');
  });
  return {play, clear};
}
