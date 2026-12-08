const fridayIcon = new URL('./brand/friday.png', import.meta.url).href;

export function mountFridayCareEntry(container, consoleAddress = container.dataset.fridayCare) {
  if (!consoleAddress) return null;
  let destination;
  try {
    destination = new URL(consoleAddress, document.baseURI);
  } catch {
    return null;
  }
  if (!['https:', 'http:'].includes(destination.protocol) || destination.username || destination.password) return null;
  destination.hash = 'care';

  const link = document.createElement('a');
  link.className = 'friday-care-entry';
  link.href = destination.href;

  const mark = document.createElement('img');
  mark.className = 'friday-care-entry-mark';
  mark.src = fridayIcon;
  mark.alt = '';
  mark.width = 40;
  mark.height = 40;

  const text = document.createElement('span');
  text.className = 'friday-care-entry-text';
  const name = document.createElement('strong');
  name.textContent = 'Friday 看护记录';
  const detail = document.createElement('span');
  detail.textContent = '日报、镜头状态和重点片段';
  text.append(name, detail);

  const arrow = document.createElement('span');
  arrow.className = 'friday-care-entry-arrow';
  arrow.setAttribute('aria-hidden', 'true');
  arrow.textContent = '→';
  link.append(mark, text, arrow);
  container.replaceChildren(link);
  return link;
}

for (const container of document.querySelectorAll('[data-friday-care]')) mountFridayCareEntry(container);
