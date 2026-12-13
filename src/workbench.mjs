import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { createReadStream, rmSync } from 'node:fs';
import { mkdtemp, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pipeline } from 'node:stream/promises';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

export const workbenchFiles = [
  ['/workbench.html', 'text/html; charset=utf-8'],
  ['/workbench.css', 'text/css'],
  ['/workbench.mjs', 'text/javascript'],
  ['/bending-calculator/index.html', 'text/html; charset=utf-8'],
  ['/bending-calculator/styles.css', 'text/css'],
  ...['calculator','calculator-core'].map(n => ['/bending-calculator/'+n+'.js', 'text/javascript']),
  ...[1,2,3,4,6,7,8].map(n => ['/bending-calculator/picture/image'+n+'.svg','image/svg+xml']),
];
const root = fileURLToPath(new URL('../', import.meta.url));
const python = process.env.XY_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const freecad = process.env.FREECAD_PYTHON || process.env.XYCAD_CAD_PYTHON;
const run = promisify(execFile);
const jobs = new Map();
const lifetime = 30 * 60 * 1000;
const formats = new Map([
  ['split',['step','stp','igs','iges','brep']], ['repair',['step','stp','igs','iges','brep']],
  ['part',['json']], ['assembly',['json']], ['inspect',['dxf']], ['verify',['step','stp']],
  ['extrude',['dxf']], ['restore',['pdf','png','jpg','jpeg','bmp','tif','tiff','webp']],
]);
const outputs = ['blanking_pack.zip','reference_blanking.zip','bom.csv','model.step','model.FCStd','structure.zip','result.json','model.stl','section.png',
  'preview.png','input.json','source.dxf','drawing.dxf','sources.zip','plan.json','inspection.json'];
let active = 0;
function fail(status, message) { throw Object.assign(new Error(message), {status}); }
async function discard(id) {
  const job = jobs.get(id);
  if (!job) return;
  await rm(job.dir, {recursive:true, force:true, maxRetries:3});
  jobs.delete(id);
}
setInterval(() => {
  for (const [id,job] of jobs) if (Date.now() >= job.expires) discard(id).catch(() => {});
},60000).unref();
process.on('exit', () => {
  for (const job of jobs.values()) {
    try { rmSync(job.dir,{recursive:true,force:true}); } catch {}
  }
});

async function invoke(exe, script, args, dir) {
  const env = {...process.env, PYTHONUTF8:'1', QT_QPA_PLATFORM:'offscreen', MPLBACKEND:'Agg'};
  if (exe === freecad) { delete env.PYTHONPATH; delete env.PYTHONHOME; }
  try {
    await run(exe,['-B',join(root,script),...args],{cwd:dir,env,windowsHide:true,timeout:120000,maxBuffer:4*1024*1024});
  } catch (error) {
    if (error.code === 'ENOENT') fail(503,'未找到 Python，请检查 XY_PYTHON 或 FREECAD_PYTHON。');
    if (error.killed) fail(408,'处理超过两分钟，请简化输入文件。');
    const missing = /ModuleNotFoundError: No module named '([\w.]+)'/.exec(error.stderr);
    if (missing) fail(503,'缺少模块 '+missing[1]+'，请按 README 安装对应依赖。');
    fail(422,'无法处理此文件，请检查几何、文件格式和本机运行环境。');
  }
}

async function compute(kind, ext, data, factor, dir) {
  if (['part','assembly','extrude'].includes(kind) && !freecad)
    fail(503,'请先设置 FREECAD_PYTHON，指向能导入 FreeCAD 的 Python。');
  if (kind === 'part' || kind === 'assembly') {
    let input;
    try { input = JSON.parse(data.toString('utf8')); } catch { fail(400,'请输入有效的 JSON 参数。'); }
    if (!input || Array.isArray(input) || typeof input !== 'object') fail(400,'请输入建模参数对象。');
    if (kind === 'assembly') {
      const ids = new Set();
      if (!Array.isArray(input.parts) || !Array.isArray(input.layout?.groups) ||
          input.parts.length + input.layout.groups.length > 100) fail(400,'请检查零件和装配组定义，总数上限 100。');
      for (const entry of [...input.parts,...input.layout.groups]) {
        const key = entry?.id;
        if (typeof key !== 'string' || !/^[a-zA-Z0-9_-]{1,48}$/.test(key) || ids.has(key.toLowerCase()))
          fail(400,'零件与装配组 ID 须唯一，只能使用字母、数字、短横线或下划线。');
        ids.add(key.toLowerCase());
      }
      if (input.parts.some(p=>p.geometry?.profile==='preparedPart')) fail(400,'请提供零件几何参数。');
    }
    await writeFile(join(dir,'input.json'),data);
    await invoke(freecad, 'modeling/'+(kind === 'part'?'build-drawing-model.py':'build-model-structure.py'),[dir],dir);
  } else {
    await writeFile(join(dir,'source.'+ext),data);
    await invoke(python,'engine/task.py',[kind,ext,String(factor)],dir);
  }
  const result = JSON.parse(await readFile(join(dir,'result.json'),'utf8'));
  if (result.error || result.ok === false) fail(422,String(result.error || '核对未通过').replaceAll(dir,'[任务目录]').slice(0,320));
  return {solids:result.solids,volume:result.volume,bounds:result.bounds,bbox:result.bbox,
    note:result.note || result.sourceComparison?.finding, pages:result.pages,entities:result.entities};
}

export async function handleTask(req,res,route,json) {
  const host = req.headers.host;
  if (!/^(localhost|127\.0\.0\.1)(:\d+)?$/.test(host) ||
      (req.headers.origin && req.headers.origin !== 'http://'+host)) fail(403,'仅允许本机同源请求。');
  if (route === '/api/tasks' && req.method === 'POST') {
    if (req.headers['x-xy-task'] !== 'local') fail(403,'请从工作台提交任务。');
    const kind = req.headers['x-kind'], ext = req.headers['x-format'];
    if (!formats.get(kind)?.includes(ext)) fail(400,'任务与文件格式不匹配。');
    const factor = Number(req.headers['x-factor'] ?? 1);
    if (!(factor > 0 && factor <= (kind==='split'?1:kind==='extrude'?200:10000))) fail(400,'请检查板厚或比例。');
    const limit = (ext==='json'?0.5:kind==='extrude'?4:32)*1024*1024;
    const size = Number(req.headers['content-length']);
    if (!Number.isInteger(size) || size<=0 || size>limit) fail(413,'请提交非空文件，上限 '+limit/1048576+' MB。');
    if (active >= 2 || jobs.size >= 24) fail(429,'任务位已满，请等待或清除旧结果。');
    active++;
    const id = randomUUID();
    try {
      req.setTimeout(30000,()=>req.destroy());
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      req.setTimeout(0);
      const dir = await mkdtemp(join(tmpdir(),'xy-work-'));
      const job = {dir,expires:Infinity,files:[]};
      jobs.set(id,job);
      const summary = await compute(kind,ext,Buffer.concat(chunks),factor,dir);
      for (const name of outputs) {
        const file = await stat(join(dir,name)).catch(()=>null);
        if (file?.isFile() && file.size) job.files.push(name);
      }
      job.expires = Date.now()+lifetime;
      return json(res,201,{id,files:job.files,summary,expires:job.expires});
    } catch (error) {
      await discard(id);
      throw error;
    } finally { active--; }
  }
  const match = /^\/api\/tasks\/([a-f0-9-]{36})(?:\/([\w.]+))?$/.exec(route);
  const job = match && jobs.get(match[1]);
  if (!job || Date.now()>=job.expires) fail(404,'任务不存在或已过期。');
  const [,id,name] = match;
  if (req.method==='DELETE' && !name && req.headers['x-xy-task']==='local') {
    await discard(id);
    return json(res,200,{removed:true});
  }
  if (req.method!=='GET' || !job.files.includes(name)) fail(404,'结果文件不存在。');
  const png = name.endsWith('.png');
  res.writeHead(200,{'Content-Type':png?'image/png':'application/octet-stream',
    'Cache-Control':'no-store','Content-Disposition':(png?'inline':'attachment')+'; filename="'+name+'"'});
  await pipeline(createReadStream(join(job.dir,name)),res);
}
