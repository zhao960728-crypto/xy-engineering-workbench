const el = id => document.getElementById(id);
const modes = {
  part: ['生成零件','输入毫米尺寸，生成可编辑的 FreeCAD 零件与 STEP，并回读体积和外形。','示例为 80 × 40 × 5 mm 平板，带一个直径 10 mm 的通孔。需要 FreeCAD。'],
  assembly: ['生成装配','按零件定义和放置坐标装配，检查实体干涉，导出 STEP 和明细包。','示例包含两块平板。位置用毫米，旋转用度。需要 FreeCAD。'],
  restore: ['提取原稿','拆分 PDF 或图片。矢量 PDF 可提取线稿 DXF，扫描件和照片保留逐页图像。','比例为 1∶2 时填 2。默认按纸面毫米提取，无法自行确认实物尺寸。文件上限 32 MB。','.pdf,.jpg,.jpeg,.png,.bmp,.webp,.tif,.tiff','图纸比例倍数'],
  inspect: ['读取 DXF','从实际文件读取实体、原生尺寸与坐标，生成预览和 JSON 记录。','文件上限 32 MB。尺寸是否符合原稿还需对照检查。','.dxf'],
  extrude: ['生成 STEP','从已定标的闭合 DXF 生成等厚模型，回读检查外形、孔槽和体积。','文件上限 4 MB。优先采用图内明确的板厚，缺失时才使用下方值试算。需要 CadQuery 和 FreeCAD。','.dxf','缺少标注时的参考板厚 (mm)'],
  split: ['拆分装配','按几何识别零件与数量，打包 STEP、BOM 和可生成的钣金展开图。','K 因子按实际板材和工艺填写。参考下料图单独打包，投产前请核对。上限 32 MB，需要 CadQuery。','.step,.stp,.igs,.iges,.brep','展开 K 因子'],
  repair: ['修复并回读','检查自由边、缝合曲面并回读导出的 STEP，保留修复前后诊断。','默认关闭自动补洞。请核对曲面和尺寸，修复结果可能仍未闭合。上限 32 MB，需要 CadQuery。','.step,.stp,.igs,.iges,.brep'],
  verify: ['核对 STEP','重新读取实体，核对闭合性、外形与体积，输出网格和预览。','文件上限 32 MB。需要 CadQuery，几何检查无法替代加工复核。','.step,.stp']
};
const examples = {
  part: {profile:'rectangle',length:80,width:40,thickness:5,holes:[{type:'circle',x:20,y:15,d:10}]},
  assembly: {name:'Two plates',parts:[{id:'plate',name:'Base plate',geometry:{profile:'rectangle',length:80,width:40,thickness:5,holes:[]}}],
    layout:{root:'assembly',count:2,groups:[{id:'assembly',name:'Two plates',children:[0,95].map((x,i)=>({ref:'plate',name:'Plate '+(i+1),origin:[x,0,0],rotation:[0,0,0]}))}]}}
};
const tabs = [...document.querySelectorAll('button[data-mode]')];
const jobs = new Map(), drafts = new Map(), running = new Set();
let mode;
function showResults() {
  const job = jobs.get(mode);
  el('clear').hidden = !job?.id;
  el('run').disabled = running.has(mode);
  el('run').textContent = running.has(mode) ? '处理中…' : modes[mode][0];
  const box = el('result');
  box.replaceChildren();
  function add(tag,text,style='') {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = style;
    box.append(node);
    return node;
  }
  if (!job) return box.append(el('empty').content.cloneNode(true));
  if (job.error) return add('p',job.error,'error');
  if (running.has(mode)) return add('p','正在本机处理，请保持页面打开。');
  if (job.expires <= Date.now()) return add('p','文件已过期，请重新运行。');
  if (job.lastError) add('p',job.lastError+' 以下为上次成功的结果。','error');
  const {summary:s,files,id} = job;
  const dir = '/api/tasks/'+id+'/';
  const size = s.bounds?.slice(3).map((n,i)=>n-s.bounds[i]) || (s.bbox && Object.values(s.bbox));
  if (s.solids) add('strong',s.solids+' 个实体 · '+Number(s.volume.toFixed(3))+' mm³');
  if (size) add('p',size.map(v=>Number(v.toFixed(4))).join(' × ')+' mm');
  if (s.pages) add('strong','已处理 '+s.pages+' 页');
  if (s.entities) add('p',s.entities+' 个图元');
  if (s.note) add('p',s.note);
  if (files.includes('preview.png')) {
    const img = add('img','');
    img.alt = mode==='restore'?'原稿首页':'文件预览';
    img.src = dir+'preview.png';
  }
  for (const name of files.filter(n=>n.endsWith('.step') || n.endsWith('.dxf'))) {
    const link = add('a','打开 '+name+' 预览与测量 ↗','primary');
    link.href = '/viewer?result='+id+'/'+name;
    link.target = '_blank';
    link.rel = 'noopener';
  }
  for (const name of files) {
    const link = add('a','下载 '+name);
    link.href = dir+name;
    link.download = name;
  }
}
function loadExample() { el('spec').value = JSON.stringify(examples[mode],null,2); }
function select(next) {
  if (mode === next) return;
  if (mode) drafts.set(mode,el('spec').value);
  mode = next;
  for (const tab of tabs) {
    if (tab.dataset.mode===mode) {
      tab.setAttribute('aria-current','page');
      el('title').textContent = tab.textContent;
    } else tab.removeAttribute('aria-current');
  }
  const [,intro,help,accept,factor] = modes[mode];
  el('intro').textContent = intro;
  el('help').textContent = help;
  el('params').hidden = el('spec').disabled = !!accept;
  el('upload').hidden = el('file').disabled = !accept;
  el('file').accept = accept || '';
  el('file').value = '';
  el('factor').hidden = el('scale').disabled = !factor;
  el('factor').firstElementChild.textContent = factor || '';
  el('scale').value = mode==='restore'?'1':mode==='split'?'0.40':'';
  if (!accept) {
    if (drafts.has(mode)) el('spec').value = drafts.get(mode);
    else loadExample();
  }
  showResults();
}
async function remove(job) {
  if (!job?.id) return;
  const r = await fetch('/api/tasks/'+job.id,{method:'DELETE',headers:{'X-XY-Task':'local'}});
  if (!r.ok && r.status!==404) throw Error('清除失败，请重试。');
}
el('clear').onclick = async () => {
  const key=mode, old=jobs.get(key);
  try {
    await remove(old);
    if (jobs.get(key)===old) jobs.delete(key);
    showResults();
  } catch (error) { el('result').append(error.message); }
};
el('task').onsubmit = async event => {
  event.preventDefault();
  const key = mode;
  if (running.has(key)) return;
  const previous = jobs.get(key);
  const file = el('file').files[0];
  const body = file || el('spec').value;
  const headers = {'X-XY-Task':'local','X-Kind':key,'X-Format':file?file.name.split('.').pop().toLowerCase():'json',
    'X-Factor':el('scale').disabled?'1':el('scale').value,'Content-Type':'application/octet-stream'};
  running.add(key);
  jobs.set(key,{});
  showResults();
  try {
    const res = await fetch('/api/tasks',{method:'POST',headers,body});
    const job = await res.json();
    if (!res.ok) throw Error(job.error || '处理失败。');
    jobs.set(key,job);
    remove(previous).catch(()=>{});
  } catch (error) {
    jobs.set(key,previous?.id ? {...previous,lastError:error.message} : {error:error.message});
  } finally {
    running.delete(key);
    if (mode===key) showResults();
  }
};
el('reset').onclick = loadExample;
for (const tab of tabs) tab.onclick = ()=>select(tab.dataset.mode);
select('part');
