(() => {
  "use strict";
  const $ = selector => document.querySelector(selector);
  const password = $("#pw");
  if (password) {
    $("#reveal").onclick = event => {
      const reveal = password.type === "password";
      password.type = reveal ? "text" : "password";
      event.currentTarget.setAttribute("aria-pressed", String(reveal));
      event.currentTarget.setAttribute("aria-label", reveal ? "Hide password" : "Show password");
    };
    return;
  }

  const drawer = $("#sidebar");
  const menu = $("#menu");
  const actions = $(".actions");
  const more = $("#all-pages");
  let opener = menu;
  function setDrawer(open) {
    if (open) {
      opener = document.activeElement === more ? more : menu;
      actions.open = false;
    }
    more.setAttribute("aria-expanded", String(open));
    document.body.classList.toggle("nav-open", open);
    menu.setAttribute("aria-expanded", String(open));
    $(".stage").inert = open;
    $(".dock").inert = open;
    if (open) (drawer.querySelector("a.on") || drawer.querySelector("a.brand")).focus();
    else opener.focus();
  }
  more.onclick = menu.onclick = () => setDrawer(true);
  $("#close-menu").onclick = () => setDrawer(false);
  document.addEventListener("click", event => {
    if (!actions.contains(event.target)) actions.open = false;
    if (document.body.classList.contains("nav-open") && !event.target.closest(".side,#menu,#all-pages")) setDrawer(false);
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      if (actions.open) {
        actions.open = false;
        actions.querySelector("summary").focus();
      }
      if (document.body.classList.contains("nav-open")) setDrawer(false);
    }
  });
  matchMedia("(max-width:860px)").addEventListener("change", () => {
    if (document.body.classList.contains("nav-open")) setDrawer(false);
  });

  $("#theme").onclick = () => {
    const root = document.documentElement;
    root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
    try { localStorage.setItem("adm-theme",root.dataset.theme); } catch {}
  };
  const finder = $("#finder"), receipt = $("#receipt");
  function find() {
    if (!$("dialog[open]")) {
      if (document.body.classList.contains("nav-open")) setDrawer(false);
      finder.showModal();
      finder.querySelector("input").focus();
    }
  }
  $("#find").onclick = find;
  document.addEventListener("keydown", event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      find();
    }
  });
  document.querySelectorAll("button.receipt").forEach(btn => {
    btn.onclick = () => {
      receipt.querySelector("div").replaceChildren(btn.nextElementSibling.content.cloneNode(true));
      receipt.showModal();
    };
  });
  receipt.addEventListener("click", async event => {
    const btn = event.target.closest("button.copy-ref");
    if (!btn) return;
    const field = btn.parentElement.nextElementSibling;
    try {
      await navigator.clipboard.writeText(field.textContent);
      btn.textContent = "Copied";
    } catch {
      window.getSelection().selectAllChildren(field);
      btn.textContent = "Selected";
    }
  });
  const toast = $(".flash:not(.inline)");
  if (toast) setTimeout(() => {
    toast.classList.add("out");
    setTimeout(() => toast.remove(),400);
  },4200);
  const url = new URL(location.href);
  if (url.searchParams.has("m")) {
    url.searchParams.delete("m");
    url.searchParams.delete("ok");
    history.replaceState(null,"",url.pathname+url.search+url.hash);
  }
  function filter(input, items, key, empty) {
    if (!$(input)) return;
    $(input).oninput = event => {
      const query = event.target.value.trim().toLowerCase();
      let matches = 0;
      document.querySelectorAll(items).forEach(item => {
        item.hidden = !item.querySelector(key).textContent.toLowerCase().includes(query);
        if (!item.hidden) matches++;
      });
      $(empty).hidden = matches > 0;
    };
  }
  filter("#price-search",".price-item",".person","#price-empty");
  filter("#settings-search",".setting","div","#no-settings");

  document.querySelectorAll(".compose-tools").forEach(tools => {
    const field = tools.closest("form").querySelector("textarea");
    const counter = tools.querySelector("small");
    function count() { counter.textContent = field.value.length+" / "+field.maxLength; }
    field.addEventListener("input",count);
    count();
    function insert(start, end, markup, selectionStart, selectionEnd) {
      if (field.value.length - (end-start) + markup.length > field.maxLength) {
        counter.textContent = "Too long";
        return;
      }
      field.setRangeText(markup,start,end,"end");
      field.focus();
      field.setSelectionRange(selectionStart,selectionEnd);
      field.dispatchEvent(new Event("input",{bubbles:true}));
    }
    tools.querySelectorAll("[data-tag]").forEach(btn => btn.onclick = () => {
      const start = field.selectionStart, end = field.selectionEnd;
      const open = "<"+btn.dataset.tag+">", close = "</"+btn.dataset.tag+">";
      const wrapped = open + field.value.slice(start,end) + close;
      insert(start,end,wrapped,start+open.length,end+open.length);
    });
    tools.querySelector("select").onchange = event => {
      const option = event.target.selectedOptions[0];
      if (!option.value) return;
      const markup = '<tg-emoji emoji-id="'+option.value+'">'+option.dataset.glyph+'</tg-emoji> ';
      const at = field.selectionEnd, next = at+markup.length;
      insert(at,at,markup,next,next);
      event.target.selectedIndex = 0;
    };
  });

  const reports = $(".reports");
  if (reports) {
    const links = [...reports.querySelectorAll("nav a")];
    function selectReport() {
      const active = links.find(a => a.hash === location.hash) || links[0];
      for (const a of links) {
        document.getElementById(a.hash.slice(1)).hidden = a !== active;
        if (a === active) a.setAttribute("aria-current","location");
        else a.removeAttribute("aria-current");
      }
    }
    links.forEach(a => {
      a.onclick = event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        history.replaceState(null,"",a.hash);
        selectReport();
      };
    });
    window.addEventListener("hashchange",selectReport);
    selectReport();
  }

  const plot = $(".plot");
  if (!plot) return;
  const ns = "http://www.w3.org/2000/svg";
  function add(parent, tag, attrs, text) {
    const item = document.createElementNS(ns, tag);
    Object.entries(attrs).forEach(([name, value]) => item.setAttribute(name, value));
    if (text !== undefined) item.textContent = text;
    parent.append(item);
    return item;
  }

  // Cubic curves stay between consecutive samples, even around a loss or a zero day.
  function line(svg, id, points, color, fill, base, stroke) {
    const path = points.reduce((d, [x, y], i) => {
      if (!i) return 'M'+x+','+y;
      const [prevX, prevY] = points[i-1], offset = (x-prevX) * .38;
      return d+' C'+(prevX+offset)+','+prevY+' '+(x-offset)+','+y+' '+x+','+y;
    }, "");
    if (fill) {
      const gradient = add(add(svg,"defs",{}),"linearGradient",{id,x1:0,x2:0,y1:0,y2:1});
      add(gradient,"stop",{offset:"0%","stop-color":color,"stop-opacity":.21});
      add(gradient,"stop",{offset:"100%","stop-color":color,"stop-opacity":.005});
      add(svg,"path",{d:path+' L'+points[points.length-1][0]+','+base+' L'+points[0][0]+','+base+' Z',fill:'url(#'+id+')'});
    }
    return add(svg,"path",{d:path,stroke:color,fill:"none","stroke-width":stroke,"stroke-linecap":"round"});
  }

  const data = JSON.parse(plot.dataset.points);
  const previous = JSON.parse(plot.dataset.previous || "[]");
  const compare = $("#compare");
  const svg = plot.querySelector("svg"), tip = $(".plot-tip");
  const fields = {
    revenue: [1,"Revenue"], profit: [2,"Profit"], orders: [3,"Orders"], users: [4,"New users"],
    new: [1,"New users"], total: [2,"Total users"]
  };
  const modes = document.querySelectorAll(".plot-mode button");
  const measures = document.querySelectorAll("[data-measure]");
  let mode = $(".plot-mode [aria-pressed=true]").dataset.mode;
  let metric = compare ? "revenue" : mode;
  // Keep chart choices when the reporting period changes. Store no sales data.
  function saveView() {
    if (!compare) return;
    try {
      sessionStorage.setItem("admin-growth", JSON.stringify([metric,mode,compare.checked]));
    } catch {}
  }
  if (compare) {
    try {
      const [field, style, paired] = JSON.parse(sessionStorage.getItem("admin-growth") || "[]");
      if ([...measures].some(b => b.dataset.measure === field)) metric = field;
      if ([...modes].some(b => b.dataset.mode === style)) mode = style;
      if (typeof paired === "boolean") compare.checked = paired;
    } catch {}
    measures.forEach(b => b.setAttribute("aria-pressed",String(b.dataset.measure === metric)));
    modes.forEach(b => b.setAttribute("aria-pressed",String(b.dataset.mode === mode)));
  }
  const palette = ["var(--violet)", "var(--prior)"];
  function dayLabel(row) {
    return new Date(row[0]+"T00:00:00Z").toLocaleDateString("en-GB",
      {day:"numeric", month:"short", timeZone:"UTC"});
  }
  function values(rows, field, cumulative) {
    let sum = 0;
    return rows.map(row => cumulative ? (sum += row[field]) : row[field]);
  }
  const dates = data.map(dayLabel);
  let index = data.length-1, left, right, topY, bottom, scales, cursor, datasets;
  const money = () => metric === "revenue" || metric === "profit";
  function format(value, compact=false) {
    if (Math.abs(value) < .005) value = 0;
    const number = Math.abs(value).toLocaleString(compact ? "en-IN" : "en-US", {
      notation: compact && Math.abs(value)>=1000 ? "compact" : "standard", maximumFractionDigits:2
    });
    return (value<0 ? "−" : "")+(money() ? "₹" : "")+number;
  }
  function readout(visible) {
    if (!compare) return;
    const total = [...measures].find(btn => btn.dataset.measure === metric).querySelector("strong").textContent;
    const fullPeriod = mode === "running" && index === data.length - 1;
    $("#period-value").textContent = !visible || fullPeriod ? total : format(datasets[0][index]);
    $("#period-caption").textContent = visible
      ? (mode === "running" ? "Through " : "") + dates[index]
      : "Last " + data.length + " days";
  }
  function inspect(i, visible=true) {
    if (!scales) return;
    index = Math.max(0, Math.min(data.length-1,i));
    const x = scales[0][index][0];
    readout(visible);
    const lines = datasets.map((set,k) =>
      dayLabel((k ? previous : data)[index])+"   "+
      (compare && visible && !k ? $("#period-value").textContent : format(set[index])));
    const label = [fields[metric][1]+(mode === "running" ? " · cumulative" : ""), ...lines].join("\n");
    plot.setAttribute("aria-valuenow",index+1);
    plot.setAttribute("aria-valuetext",label);
    tip.hidden = !visible;
    cursor.replaceChildren();
    if (!visible) return;
    add(cursor,"line",{x1:x,x2:x,y1:topY,y2:bottom,stroke:"var(--mu)","stroke-dasharray":"4 4"});
    datasets.forEach((_,k) => add(cursor,"circle",{cx:x,cy:scales[k][index][1],r:4.5,
      fill:palette[k],stroke:"var(--surface)","stroke-width":2}));
    tip.textContent = compare && lines.length > 1 ? "Previous period\n" + lines[1] : label;
    if (compare && lines.length === 1) tip.hidden = true;
    tip.style.left = Math.max(0, x+tip.offsetWidth+16>plot.clientWidth ? x-tip.offsetWidth-12 : x+12)+"px";
  }
  function draw() {
    const w = plot.clientWidth, h = plot.clientHeight;
    if (w < 120) return;
    svg.replaceChildren();
    const sales = money();
    const [field, name] = fields[metric];
    if (compare) $("#growth-heading").textContent = name;
    datasets = [values(data, field, mode === "running")];
    if (compare && compare.checked) datasets.push(values(previous, field, mode === "running"));
    const high = Math.max(0,...datasets.flat());
    const low = mode === "total" ? Math.max(0,Math.min(...datasets[0])-1) : Math.min(0,...datasets.flat());
    const rough = (high-low || 4) / 4;
    const scale = Math.pow(10, Math.floor(Math.log10(rough)));
    const tick = [1,1.5,2,2.5,3,4,5,6,8,10].map(n => scale*n).find(v =>
      v >= rough && (sales || Number.isInteger(v)));
    const step = Math.max(sales ? .01 : 1, tick || Math.ceil(rough));
    const min = Math.floor(low/step)*step;
    const max = Math.ceil(high/step)*step || (low<0 ? 0 : 4*step);
    left = Math.max(format(min,mode!=="total").length,format(max,mode!=="total").length)*7+13;
    right = w-21; topY = 10; bottom = h-29;
    const px = i => left+(right-left)*i/Math.max(1,data.length-1);
    const py = v => topY+(bottom-topY)*(max-v)/(max-min);
    for (let v=min; v<=max+step/2; v+=step) {
      const y = py(v);
      add(svg,"line",{x1:left,x2:right,y1:y,y2:y,stroke:"var(--chart-grid)","stroke-dasharray":"4 4"});
      add(svg,"text",{x:left-10,y:y+4,"text-anchor":"end"},format(Math.abs(v)<.0001?0:v,mode!=="total"));
    }
    const spacing = Math.max(1,Math.ceil(56*(data.length-1)/(right-left)));
    const count = Math.max(2,Math.floor((data.length-1)/spacing)+1);
    for (let i=0;i<count;i++) {
      const j = Math.round(i*(data.length-1)/(count-1));
      add(svg,"text",{x:px(j),y:h-4,"text-anchor":"middle"},dates[j]);
    }
    scales = datasets.map(values => values.map((v,i) => [px(i),py(v)]));
    if (scales[1]) {
      const baseline = line(svg,"before",scales[1],palette[1],false,0,2);
      baseline.setAttribute("stroke-dasharray","5 5");
    }
    line(svg,"area",scales[0],palette[0],true,py(Math.max(0,min)),2.7);
    const [cx,cy] = scales[0][scales[0].length-1];
    if (compare) add(svg,"circle",{cx,cy,r:9,fill:palette[0],opacity:.16});
    add(svg,"circle",{cx,cy,r:4.5,fill:palette[0],stroke:"var(--surface)","stroke-width":2});
    cursor = add(svg,"g",{});
    inspect(index,document.activeElement===plot);
  }
  function choose(buttons, btn) {
    buttons.forEach(b => b.setAttribute("aria-pressed",String(b===btn)));
    saveView();
    draw();
    if (svg.animate && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      svg.animate([{opacity:.46},{opacity:1}],{duration:200,easing:"ease-out"});
    }
  }
  modes.forEach(btn => {
    btn.onclick = () => {
      mode = btn.dataset.mode;
      if (!compare) metric = mode;
      choose(modes,btn);
    };
  });
  measures.forEach(btn => {
    const trace = btn.querySelector(".trace");
    if (trace) {
      const samples = values(data, fields[btn.dataset.measure][0], false);
      const lo = Math.min(...samples), span = Math.max(...samples) - lo;
      const points = samples.map((value,i) => [
        2 + 88 * i / Math.max(1, samples.length - 1), span ? 28 - 24 * (value - lo) / span : 16
      ]);
      line(trace, "mini-" + btn.dataset.measure, points, "currentColor", true, 32, 1.8);
    }
    btn.onclick = () => {
      metric = btn.dataset.measure;
      choose(measures,btn);
    };
  });
  if (compare) compare.onchange = () => { saveView(); draw(); };
  function move(event) {
    if (!scales || right <= left) return;
    const pos = event.clientX-plot.getBoundingClientRect().left;
    inspect(Math.round((pos-left)/(right-left)*(data.length-1)));
  }
  plot.onpointermove = plot.onpointerdown = move;
  plot.onpointercancel = () => inspect(index,false);
  if (compare) {
    document.addEventListener("pointerdown", event => {
      if (!plot.contains(event.target) && scales) inspect(index,false);
    });
  }
  plot.onpointerleave = event => { if(event.pointerType==="mouse") inspect(index,false); };
  plot.onfocus = () => inspect(index);
  plot.onblur = () => inspect(index,false);
  plot.onkeydown = event => {
    const keys = {ArrowLeft:index-1,ArrowRight:index+1,Home:0,End:data.length-1};
    if (Object.hasOwn(keys,event.key)) { event.preventDefault(); inspect(keys[event.key]); }
    if (event.key==="Escape") inspect(index,false);
  };
  new ResizeObserver(draw).observe(plot);
  draw();

})();
