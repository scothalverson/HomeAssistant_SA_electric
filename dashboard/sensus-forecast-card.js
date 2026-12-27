// Optional Home Assistant dashboard card. All data comes from local sensor attributes.
const utilities = ["electric", "gas", "water"];
const names = ["Electricity", "Gas", "Water"];
const colors = ["#467ccd", "#dc8440", "#299e91"];
const ink = "var(--primary-text-color)";
const muted = "var(--secondary-text-color)";

class SensusForecastCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.observer = new ResizeObserver(() => this.draw());
  }
  connectedCallback() { this.observer.observe(this); }
  disconnectedCallback() { this.observer.disconnect(); }
  getCardSize() { return 8; }
  setConfig(config) {
    this.ids = utilities.map(u => config[u] || `sensor.sensus_analytics_${u}_weather_forecast`);
    this.last = null;
  }
  set hass(hass) {
    const entries = this.ids.map(id => hass.states[id]);
    if (this.last && entries.every((e, i) => e === this.last[i])) return;
    this.last = entries;
    this.fahrenheit = hass.config.unit_system.temperature === "°F";
    this.money = new Intl.NumberFormat(hass.locale?.language || "en", {
      style: "currency", currency: hass.config.currency || "USD"
    });
    const lists = entries.map(e => e && !["unavailable", "unknown"].includes(e.state)
      ? (e.attributes.daily_forecast || []) : []);
    this.rows = [];
    for (const day of lists[0]) {
      const points = lists.map(list => list.find(p => p.date === day.date));
      if (!/^\d{4}-\d{2}-\d{2}$/.test(day.date) || !Number.isFinite(day.high_c) ||
          !points.every(p => p && Number.isFinite(p.cost))) continue;
      const costs = points.map(p => p.cost);
      const date = new Date(day.date + "T12:00:00");
      this.rows.push({
        date: day.date, short: date.toLocaleDateString(undefined, {month: "short", day: "numeric"}),
        costs, total: costs.reduce((a,b) => a+b, 0),
        high: this.fahrenheit ? day.high_c*1.8+32 : day.high_c,
        rain: day.rain_mm
      });
    }
    this.openMeteo = entries[0]?.attributes.source === "open_meteo";
    this.stale = entries.some(e => e?.attributes.weather_issues?.length);
    this.draw();
  }
  draw() {
    if (!this.rows) return;
    const root = this.shadowRoot;
    const n = this.rows.length;
    if (!n) {
      root.innerHTML = "<ha-card style='display:block;padding:18px'>Waiting for daily forecasts from all three meters.</ha-card>";
      return;
    }
    const w = Math.max(250, this.clientWidth - 28);
    const left = 33, right = w - 32, top = 16, bottom = 190, height = bottom - top;
    const dx = (right - left) / n;
    const x = i => left + (i + 0.5) * dx;
    const unit = this.fahrenheit ? "°F" : "°C";
    const min = Math.min(0,...this.rows.map(r => r.total));
    const max = Math.max(1,...this.rows.map(r => r.total));
    const step = Math.ceil((max-min)/4);
    const lo = Math.floor(min/step)*step;
    const hi = Math.ceil(max/step)*step;
    const y = value => bottom - (value-lo)*height/(hi-lo);
    const highs = this.rows.map(r => r.high);
    const cold = Math.floor((Math.min(...highs)-1)/5)*5;
    const hot = Math.ceil((Math.max(...highs)+1)/5)*5;
    const tempY = v => bottom - (v-cold)*height/(hot-cold);
    const legend = names.map((name,i) =>
      `<span><i style="background:${colors[i]}"></i>${name}</span>`).join("");
    let svg = "";
    for (let cost=lo; cost<=hi; cost+=step) {
      svg += `<path d="M${left} ${y(cost)} H${right}" stroke="currentColor" opacity=".13"/>
              <text text-anchor="end" x="${left-6}" y="${y(cost)+4}">${cost}</text>`;
    }
    for (let i=0; i<=4; i++) {
      const high = cold+(hot-cold)*i/4;
      svg += `<text x="${right+5}" y="${tempY(high)+4}">${Math.round(high)}°</text>`;
    }
    const stride = Math.max(1,Math.ceil(56/dx));
    this.rows.forEach((r,i) => {
      let sum=0;
      r.costs.forEach((cost,j) => {
        const y0=y(sum), y1=y(sum+=cost);
        svg += `<rect x="${x(i)-dx*.38}" y="${Math.min(y0,y1)}" width="${dx*.76}"
                  height="${Math.abs(y0-y1)}" fill="${colors[j]}"/>`;
      });
      if (i%stride===0 && x(i)<w-25) {
        svg+=`<text x="${x(i)}" y="211" text-anchor="middle">${r.short}</text>`;
      }
    });
    const points = this.rows.map((r,i) => `${x(i)},${tempY(r.high)}`).join(" ");
    svg+=`<polyline points="${points}" fill="none" stroke="var(--card-background-color)" stroke-width="5"/>
          <polyline points="${points}" fill="none" stroke="${ink}" stroke-width="2"/>`;
    this.rows.forEach((r,i) => {
      svg+=`<circle cx="${x(i)}" cy="${tempY(r.high)}" r="3" fill="${ink}"
                   stroke="var(--card-background-color)" stroke-width="1"/>`;
    });
    root.innerHTML = `<style>
      :host{display:block;min-width:0} ha-card{display:block;padding:16px 14px;color:${ink}}
      header{font-weight:550;font-size:17px} .legend,.detail{display:flex;flex-wrap:wrap;gap:5px 14px}
      .legend,footer{font-size:12px;color:${muted};line-height:1.5}
      .legend{margin:9px 0 3px} i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px}
      svg{width:100%;display:block;cursor:crosshair;touch-action:pan-y}
      text{fill:${muted};font-size:11px}
      .readout{margin:8px 0 10px;padding:10px;border-radius:9px;background:var(--secondary-background-color)}
      .day{font-weight:550;display:flex;justify-content:space-between;flex-wrap:wrap;gap:4px}
      .detail{font-size:13px;margin-top:6px} a{color:inherit}
      </style><ha-card>
      <header>${n}-day utility outlook</header>
      <div class="legend">${legend}<span>━ High (${unit})</span></div>
      <svg viewBox="0 0 ${w} 222" role="slider" tabindex="0" aria-label="Forecast day"
           aria-valuemin="1" aria-valuemax="${n}">
        <rect id="cursor" y="${top}" width="${dx}" height="${height}" fill="currentColor" opacity=".11"/>
        ${svg}
      </svg>
      <div class="readout"><div class="day"><span id="day"></span><span id="weather"></span></div>
        <div class="detail"></div></div>
      <footer>Tap a day to see usage charges with tax (${this.money.resolvedOptions().currency}). Monthly service and demand charges are included in the bill estimate above.
      ${this.stale ? "Weather updates delayed. " : ""}
      ${this.openMeteo ? '<a href="https://open-meteo.com/" rel="noopener" target="_blank">Weather by Open-Meteo</a>' : ""}
      </footer></ha-card>`;
    const graph = root.querySelector("svg");
    const select = index => {
      const i = Math.min(n-1,Math.max(0,index));
      const row = this.rows[i];
      this.selected = row.date;
      root.getElementById("cursor").setAttribute("x", left+i*dx);
      const headline = row.short+" · "+this.money.format(row.total);
      const rain = this.fahrenheit ? (row.rain/25.4).toFixed(2)+" in" : row.rain.toFixed(1)+" mm";
      const weather = Math.round(row.high)+unit+" high · "+rain;
      root.getElementById("day").textContent = headline;
      root.getElementById("weather").textContent = weather;
      const detail = root.querySelector(".detail");
      detail.replaceChildren(...names.map((name,j) => {
        const item = document.createElement("span");
        item.textContent = name+" "+this.money.format(row.costs[j]);
        return item;
      }));
      graph.setAttribute("aria-valuenow", i+1);
      graph.setAttribute("aria-valuetext", [headline, weather,...Array.from(detail.children,e=>e.textContent)].join(", "));
    };
    graph.onpointerdown = graph.onpointermove = event => {
      const box = graph.getBoundingClientRect();
      select(Math.floor(((event.clientX-box.left)*w/box.width-left)/dx));
    };
    graph.onkeydown = event => {
      if (["ArrowLeft","ArrowRight"].includes(event.key)) {
        event.preventDefault();
        select(this.rows.findIndex(r=>r.date===this.selected)+(event.key==="ArrowLeft"?-1:1));
      }
    };
    select(this.rows.findIndex(r => r.date===this.selected));
  }
}
if (!customElements.get("sensus-forecast-card")) customElements.define("sensus-forecast-card", SensusForecastCard);
