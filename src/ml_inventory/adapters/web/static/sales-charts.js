(() => {
  const form = document.getElementById('chart-filters');
  const start = document.getElementById('chart-start');
  const end = document.getElementById('chart-end');
  const products = document.getElementById('chart-products');
  const number = new Intl.NumberFormat('pt-BR');
  const currency = new Intl.NumberFormat('pt-BR', { style: 'currency', currency: 'BRL' });
  const points = JSON.parse(document.getElementById('chart-data').textContent);
  const sort = document.getElementById('chart-ranking-sort');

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

  document.getElementById('chart-all').addEventListener('click', () => {
    products.selectedIndex = -1;
    form.requestSubmit();
  });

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

  function draw(id, key, format, description) {
    const host = document.getElementById(id);
    if (!host) return;
    const svg = element(host, 'svg', {
      viewBox: '0 0 800 260', role: 'img', 'aria-label': description,
    });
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

    values.forEach((value, index) => {
      if (value === null) return;
      const dot = element(svg, 'circle', { cx: x(index), cy: y(value), r: 4.5, class: 'chart-point' });
      element(dot, 'title', {}, points[index].label + ' · ' + format(value));
    });
  }

  draw('units-chart', 'units', value => number.format(value), 'Unidades vendidas ao longo do tempo');
  draw('gross-chart', 'gross_cents', cents => currency.format(cents / 100), 'Faturamento bruto ao longo do tempo');
})();
