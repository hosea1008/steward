/** Read-only lift-frame skeleton. Orbit and zoom change only the local projection. */
import {t} from './i18n.js';

const $ = id => document.getElementById(id);
const colors = {left: '#51b3ff', right: '#ffad54'};
const radians = deg => deg * Math.PI / 180;
const clamp = (x, low, high) => Math.max(low, Math.min(x, high));

export const oblique = {yaw:143, tilt:26, zoom:1, focus:null};

export function draw(canvas, pose, {yaw, tilt, focus, zoom}) {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  const ratio = window.devicePixelRatio || 1;
  if (!w || !h) return;
  const ctx = canvas.getContext('2d');
  if (canvas.width !== Math.round(w*ratio) || canvas.height !== Math.round(h*ratio)) {
    canvas.width = Math.round(w*ratio);
    canvas.height = Math.round(h*ratio);
  }
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, w, h);
  if (!pose) return;
  const a = radians(yaw), e = radians(tilt);
  const axis = ([x,y,z]) => [x*Math.cos(a) - y*Math.sin(a),
    -(x*Math.sin(a) + y*Math.cos(a))*Math.sin(e) - z*Math.cos(e)];
  const arms = Object.entries(pose.arms).filter(([side]) => !focus || focus === side);
  const points = arms.flatMap(([,arm]) => {
    const {line, fingers} = arm.geometry;
    return [...line, ...fingers.flat(), line.at(-1).map((n,i) => n+100*arm.approach_xyz[i])];
  });
  if (pose.head_mm) points.push(pose.head_mm, ...(pose.head_view?.corners_mm || []));
  const screen = points.map(axis);
  const limits = i => [Math.min(...screen.map(p => p[i])), Math.max(...screen.map(p => p[i]))];
  const [left,right] = limits(0), [top,bottom] = limits(1);
  const scale = zoom * Math.min((w-68)/Math.max(900, right-left), (h-75)/Math.max(745, bottom-top));
  // Keep the base fixed during small movements. Reframe only at the edges.
  const [cx,cy] = axis([140,0,235]);
  const fit = (center,lo,hi,size) => {
    const radius = size*zoom/(2*scale);
    return clamp(center, hi-radius, lo+radius);
  };
  const ox = fit(cx,left,right,w-68), oy = fit(cy,top,bottom,h-75);
  const project = p => {
    const [x,y] = axis(p);
    return [w/2 + (x-ox)*scale, h/2 + 8 + (y-oy)*scale];
  };
  function line(points, color, width=1) {
    ctx.beginPath();
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.lineJoin = ctx.lineCap = 'round';
    for (const p of points) ctx.lineTo(...p);
    ctx.stroke();
  }
  const path = (ps,...rest) => line(ps.map(project), ...rest);
  function dot(p, color, radius) {
    ctx.beginPath();
    ctx.arc(...project(p), radius, 0, 2*Math.PI);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.strokeStyle = '#10171f';
    ctx.lineWidth = 1.6;
    ctx.stroke();
  }
  for (let j=-1400; j<=1400; j+=200) {
    const color = j === 0 ? '#39495a' : '#212d39';
    if (focus) {
      path([[-1400,0,j],[1400,0,j]], color);
      path([[j,0,-1400],[j,0,1400]], color);
    } else {
      path([[-1400,j,0],[1400,j,0]], color);
      path([[j,-1400,0],[j,1400,0]], color);
    }
  }
  const head = pose.head_mm, view = pose.head_view;
  if (head && view?.corners_mm) {
    const corners = view.corners_mm;
    ctx.setLineDash([5,5]);
    for (const corner of corners) path([head, corner], '#35584e');
    path([...corners,corners[0]], '#35584e');
    ctx.setLineDash([]);
  }
  if (head && view) {
    path([head, head.map((x,i) => x+170*view.axis_xyz[i])], '#63deb0', 2);
  }
  path(Object.values(pose.arms).map(arm => arm.geometry.line[0]), '#647688', 8);
  if (head) {
    path([[0,0,0],head], '#526677', 4);
    dot(head, '#63deb0', 8);
  }
  for (const [side,arm] of arms) {
    const color = colors[side];
    const {line: body, fingers: [f1,f2]} = arm.geometry;
    const chain = body.slice(0,-1);
    path(chain, '#0b1019', 12);
    path(chain, color, 7);
    for (const point of chain.slice(0,5)) dot(point,color,6);
    path([f1[1], f1[0], f2[0], f2[1]], color, 4);
    const tip = body.at(-1);
    dot(tip, '#fafcff', 3.7);
    const [x,y] = project(tip), [u,v] = project(tip.map((n,i) => n+100*arm.approach_xyz[i]));
    if (Math.hypot(u-x,v-y)>6) {
      line([[x,y],[u,v]], '#e5eaf0', 1.5);
      const theta = Math.atan2(v-y,u-x);
      for (const d of [-.6,.6]) line([[u,v],[u-7*Math.cos(theta+d),v-7*Math.sin(theta+d)]], '#e5eaf0', 1.5);
    }
  }
  ctx.font = '11px sans-serif';
  ctx.textAlign = 'center';
  for (const [unit,label,color] of [[[1,0,0],'poseForward','#e9a67a'],[[0,1,0],'poseLeftAxis','#80cfae'],[[0,0,1],'poseUp','#69acff']]) {
    const [x,y] = axis(unit);
    if (Math.hypot(x,y)<.15) continue;
    line([[43,h-42],[43+x*22,h-42+y*22]],color,2);
    ctx.fillStyle = color;
    ctx.fillText(t(label),43+x*32,h-38+y*32);
  }
}

export function metricCard(side) {
  const box = document.createElement('article');
  box.className = 'pose-arm ' + side;
  const header = document.createElement('h3'), posture = document.createElement('small');
  header.append(t(side === 'left' ? 'poseLeftArm' : 'poseRightArm'), posture);
  const metrics = document.createElement('dl');
  const cells = ['poseReach','poseHeight','poseGrip','poseHead'].map(key => {
    const dt = document.createElement('dt'), dd = document.createElement('dd');
    dt.textContent = t(key);
    metrics.append(dt,dd);
    return dd;
  });
  const relations = document.createElement('p'), joints = document.createElement('p');
  box.append(header,metrics,relations,joints);
  $('pose-stats').append(box);
  return arm => {
    const labels = arm.labels.filter(l => l !== 'below_shoulder' || !arm.labels.includes('reaching_down'));
    posture.textContent = labels.map(t).join(' · ') || t('poseNoLabel');
    [arm.forward_mm, arm.above_shoulder_mm, arm.gripper_mm, arm.tcp_to_head_mm].forEach((value,i) => {
      cells[i].textContent = value == null ? '—' : value.toFixed(i === 2 ? 1 : 0);
    });
    relations.textContent = [arm.tcp_in_head_frustum === undefined ? '' : t(arm.tcp_in_head_frustum ? 'poseFov' : 'poseOutside'),
      arm.trend && (arm.trend.map(t).join(' / ') || t('poseIdle'))].filter(Boolean).join(' · ');
    joints.textContent = 'J1–6   ' + arm.joints_deg.map(v => v.toFixed(1)+'°').join('  ');
  };
}

export function mountPose() {
  const canvas = $('arm-canvas'), badge = $('pose-live');
  const cards = {left: metricCard('left'), right: metricCard('right')};
  const buttons = [...document.querySelectorAll('#pose-card [data-view]')];
  let epoch = null, controller, timer, pose, drag, camera;
  const redraw = () => { if (camera) draw(canvas,pose,camera); };
  function preset(name) {
    const focus = ['left','right'].includes(name) ? name : null;
    camera = focus || name === 'top' ? {yaw: focus ? 0 : 90, tilt: focus ? 0 : 90, zoom: 1, focus} : {...oblique};
    for (const b of buttons) b.setAttribute('aria-pressed', String(b.dataset.view === name));
    redraw();
  }
  function orbit(dx,dy) {
    camera.yaw += dx;
    camera.tilt = clamp(camera.tilt+dy,-88,90);
    for (const b of buttons) b.setAttribute('aria-pressed','false');
    redraw();
  }
  function zoom(factor) { camera.zoom = clamp(camera.zoom*factor,.55,3); redraw(); }
  for (const b of buttons) b.onclick = () => preset(b.dataset.view);
  $('pose-reset').onclick = () => preset('iso');
  canvas.onpointerdown = e => { canvas.setPointerCapture(e.pointerId); drag = [e.clientX,e.clientY]; };
  canvas.onlostpointercapture = () => { drag = null; };
  canvas.onpointermove = e => {
    if (!drag || !canvas.hasPointerCapture(e.pointerId)) return;
    orbit((e.clientX-drag[0])*.45,(e.clientY-drag[1])*.45);
    drag = [e.clientX,e.clientY];
  };
  canvas.onwheel = e => { e.preventDefault(); zoom(Math.exp(-.001*e.deltaY)); };
  canvas.onkeydown = e => {
    const move = {ArrowLeft:[-8,0],ArrowRight:[8,0],ArrowUp:[0,8],ArrowDown:[0,-8]}[e.key];
    if (move) orbit(...move);
    else if (['+','=','-'].includes(e.key)) zoom(e.key === '-' ? .9 : 1.1);
    else return;
    e.preventDefault();
  };
  new ResizeObserver(redraw).observe(canvas);
  function update(value, message='') {
    pose = value;
    badge.className = 'pill ' + (pose ? 'good' : 'warn');
    badge.textContent = t(pose ? 'live' : 'waiting');
    $('pose-error').textContent = message;
    $('pose-stats').hidden = !value;
    $('pose-spacing').textContent = value ? t('poseGap')+' '+value.tcp_spacing_mm.toFixed(0)+' mm' : '';
    if (value) for (const side of ['left','right']) cards[side](value.arms[side]);
    redraw();
  }
  async function poll(id) {
    const start = performance.now();
    controller = new AbortController();
    try {
      const response = await fetch('/api/arms/pose?generation='+id, {cache:'no-store',
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(550)])});
      const data = await response.json();
      if (!response.ok || data.age_s+(performance.now()-start)/1000 > .55) throw new Error(data.error || t('poseUnknown'));
      if (epoch === id) update(data);
    } catch (e) {
      if (epoch === id) update(null, e.name === 'Error' ? e.message : t('poseUnknown'));
    } finally {
      if (epoch === id) timer = setTimeout(() => poll(id), pose ? 100 : 650);
    }
  }
  return {connect(id) {
    if (epoch === id) return;
    epoch = id;
    clearTimeout(timer);
    controller?.abort();
    update(null, t('waiting'));
    preset('iso');
    if (id !== null) poll(id);
  }};
}
