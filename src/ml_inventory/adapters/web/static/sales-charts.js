(() => {
  const form = document.getElementById('chart-filters');
  const start = document.getElementById('chart-start');
  const end = document.getElementById('chart-end');
  const productSearch = document.getElementById('chart-product-search');
  const productList = document.getElementById('chart-products-list');
  const selectVisibleBtn = document.getElementById('chart-select-visible');
  const allBtn = document.getElementById('chart-all');
  const selectedCountBadge = document.getElementById('chart-selected-count');
  const productCheckboxes = Array.from(document.querySelectorAll('input[type="checkbox"][name="product_ids"]'));
  const number = new Intl.NumberFormat('pt-BR');
  const currency = new Intl.NumberFormat('pt-BR', { style: 'currency', currency: 'BRL' });
  const points = JSON.parse(document.getElementById('chart-data').textContent);
  const sort = document.getElementById('chart-ranking-sort');

  function foldText(value) {
    return String(value || '')
      .normalize('NFD')
      .replace(/[\u0300-\u036f]/g, '')
      .toLowerCase()
      .trim();
  }

  function refreshSelectedCount() {
    if (!selectedCountBadge) return;
    const count = productCheckboxes.filter(cb => cb.checked).length;
    selectedCountBadge.textContent = count === 0 ? 'Todas as peças' : count === 1 ? '1 selecionada' : `${count} selecionada(s)`;
  }

  function updateRanking() {
    const table = document.getElementById('chart-ranking');
    const key = sort.value;
    const rows = Array.from(table.rows);
    rows.sort((a, b) => Number(b.dataset[key]) - Number(a.dataset[key]));
    table.append(...rows);
    const max = Math.max(1, Number(rows[0].dataset[key]));
    for (const row of rows) {
      const bar = row.querySelector('meter');
      const value = Number(row.dataset[key]);
      bar.max = max;
      bar.value = Math.max(0, value);
      bar.hidden = value < 0;
    }
  }

  if (sort) {
    sort.addEventListener('change', updateRanking);
    updateRanking();
  }

  const namespace = 'http://www.w3.org/2000/svg';

  productCheckboxes.forEach(cb => cb.addEventListener('change', refreshSelectedCount));

  if (productSearch && productList) {
    productSearch.addEventListener('input', () => {
      const q = foldText(productSearch.value);
      productList.querySelectorAll('.chart-product-item').forEach(item => {
        const hay = foldText(item.dataset.productFilter || item.textContent);
        item.hidden = Boolean(q) && !hay.includes(q);
      });
    });
  }

  if (selectVisibleBtn && productList) {
    selectVisibleBtn.addEventListener('click', () => {
      productList.querySelectorAll('.chart-product-item').forEach(item => {
        if (item.hidden) return;
        const cb = item.querySelector('input[type="checkbox"][name="product_ids"]');
        if (cb) cb.checked = true;
      });
      refreshSelectedCount();
    });
  }

  if (allBtn) {
    allBtn.addEventListener('click', () => {
      productCheckboxes.forEach(cb => { cb.checked = false; });
      refreshSelectedCount();
      form.requestSubmit();
    });
  }

  refreshSelectedCount();

  document.querySelectorAll('.chart-shortcut').forEach(button => button.addEventListener('click', () => {
    const today = form.dataset.today;
    const first = new Date(today + 'T12:00:00Z');
    first.setUTCDate(first.getUTCDate() - Number(button.dataset.days) + 1);
    start.value = first.toISOString().slice(0, 10);
    end.value = today;
    form.requestSubmit();
  }));

  function element(parent, tag, attributes, content) {
    const node = document.createElementNS(namespace, tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    if (content !== undefined) node.textContent = content;
    parent.appendChild(node);
    return node;
  }

  function draw(id, key, format, description, formatTooltip = format) {
    const host = document.getElementById(id);
    if (!host) return;
    const scrollWrap = document.createElement('div');
    scrollWrap.className = 'sales-chart-scroll';
    host.appendChild(scrollWrap);

    const svg = element(scrollWrap, 'svg', {
      viewBox: '0 0 800 260', role: 'img', 'aria-label': description,
    });

    const tooltip = document.createElement('div');
    tooltip.className = 'chart-tooltip';
    tooltip.setAttribute('role', 'tooltip');
    tooltip.hidden = true;
    const tooltipLabel = document.createElement('span');
    tooltipLabel.className = 'chart-tooltip-label';
    const tooltipValue = document.createElement('strong');
    tooltipValue.className = 'chart-tooltip-value';
    tooltip.append(tooltipLabel, tooltipValue);
    host.appendChild(tooltip);

    const values = points.map(point => point[key]);
    const max = Math.max(1, ...values.filter(value => value !== null));
    const step = Math.max(1, Math.ceil(max / 4));
    const limit = step * 4;
    const baselineY = 210;
    const x = i => points.length === 1 ? 439 : 97 + i * 684 / (points.length - 1);
    const y = value => baselineY - value / limit * 179;

    for (let tick = 0; tick <= 4; tick++) {
      const level = tick * step;
      element(svg, 'line', { x1: 97, x2: 781, y1: y(level), y2: y(level), class: 'chart-grid' });
      element(svg, 'text', { x: 89, y: y(level) + 4, 'text-anchor': 'end' }, format(level));
    }

    const labels = Math.min(5, points.length);
    for (let tick = 0; tick < labels; tick++) {
      const index = labels === 1 ? 0 : Math.round(tick * (points.length - 1) / (labels - 1));
      element(svg, 'text', {
        x: x(index),
        y: 238,
        'text-anchor': tick === labels - 1 && labels > 1 ? 'end' : tick === 0 && labels > 1 ? 'start' : 'middle',
      }, points[index].label);
    }

    let segment = [];
    let segmentXs = [];
    function flush() {
      if (segment.length > 1) {
        const firstX = segmentXs[0];
        const lastX = segmentXs[segmentXs.length - 1];
        const areaPoints = [...segment, `${lastX},${baselineY}`, `${firstX},${baselineY}`];
        element(svg, 'polygon', { points: areaPoints.join(' '), class: 'chart-area' });
        element(svg, 'polyline', { points: segment.join(' '), class: 'chart-line' });
      }
      segment = [];
      segmentXs = [];
    }

    values.forEach((value, index) => {
      if (value === null) {
        flush();
        return;
      }
      const px = x(index);
      segment.push(px + ',' + y(value));
      segmentXs.push(px);
    });
    flush();

    const guide = element(svg, 'line', { x1: 0, x2: 0, y1: 31, y2: baselineY, class: 'chart-guide' });
    const halo = element(svg, 'circle', { cx: 0, cy: 0, r: 10, class: 'chart-point-halo' });

    let active = null;

    function hideTooltip() {
      if (active) {
        active.group.classList.remove('is-active');
        active.dot.setAttribute('r', '4.5');
        active = null;
      }
      guide.classList.remove('is-visible');
      halo.classList.remove('is-visible');
      tooltip.hidden = true;
    }

    function showTooltip(item) {
      if (active && active !== item) {
        active.group.classList.remove('is-active');
        active.dot.setAttribute('r', '4.5');
      }
      active = item;
      item.group.classList.add('is-active');
      item.dot.setAttribute('r', '6.5');

      guide.setAttribute('x1', item.cx);
      guide.setAttribute('x2', item.cx);
      guide.classList.add('is-visible');

      halo.setAttribute('cx', item.cx);
      halo.setAttribute('cy', item.cy);
      halo.classList.add('is-visible');

      tooltipLabel.textContent = item.label;
      tooltipValue.textContent = item.valueText;
      tooltip.hidden = false;

      const hostRect = host.getBoundingClientRect();
      const dotRect = item.dot.getBoundingClientRect();
      const centerX = dotRect.left + dotRect.width / 2 - hostRect.left;
      const maxLeft = Math.max(6, host.clientWidth - tooltip.offsetWidth - 6);
      const left = Math.min(Math.max(6, centerX - tooltip.offsetWidth / 2), maxLeft);

      let top = dotRect.top - hostRect.top - tooltip.offsetHeight - 10;
      if (top < 6) {
        top = dotRect.bottom - hostRect.top + 10;
      }

      tooltip.style.left = Math.round(left) + 'px';
      tooltip.style.top = Math.round(top) + 'px';
    }

    const spacing = points.length > 1 ? 684 / (points.length - 1) : 36;
    const hitRadius = Math.max(6, Math.min(14, spacing / 2));

    values.forEach((value, index) => {
      if (value === null) return;
      const cx = x(index);
      const cy = y(value);
      const label = points[index].label;
      const valueText = formatTooltip(value);
      const group = element(svg, 'g', {
        class: 'chart-point-group',
        tabindex: '0',
        role: 'button',
        'aria-label': `${label}: ${valueText}`,
      });
      const dot = element(group, 'circle', { cx, cy, r: 4.5, class: 'chart-point' });
      element(group, 'circle', { cx, cy, r: hitRadius, class: 'chart-hit' });

      const item = { group, dot, cx, cy, label, valueText };
      group.addEventListener('mouseenter', () => showTooltip(item));
      group.addEventListener('mouseleave', () => {
        if (active === item) hideTooltip();
      });
      group.addEventListener('focus', () => showTooltip(item));
      group.addEventListener('blur', () => {
        if (active === item) hideTooltip();
      });
      group.addEventListener('click', event => {
        event.stopPropagation();
        showTooltip(item);
      });
      group.addEventListener('keydown', event => {
        if (event.key === 'Escape') {
          hideTooltip();
          group.blur();
        }
      });
    });

    svg.addEventListener('mouseleave', hideTooltip);
    scrollWrap.addEventListener('scroll', hideTooltip, { passive: true });
    window.addEventListener('resize', () => {
      if (active) showTooltip(active);
    });
    document.addEventListener('pointerdown', event => {
      if (active && !host.contains(event.target)) hideTooltip();
    });
  }

  draw(
    'units-chart',
    'units',
    value => number.format(value),
    'Unidades vendidas ao longo do tempo',
    value => `${number.format(value)} ${value === 1 ? 'unidade' : 'unidades'}`,
  );
  draw('gross-chart', 'gross_cents', cents => currency.format(cents / 100), 'Faturamento bruto ao longo do tempo');
})();
