import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import core from '../public/bending-calculator/calculator-core.js';

async function service(t) {
  const child=spawn(process.execPath,[fileURLToPath(new URL('../server.mjs',import.meta.url))],
    {env:{...process.env,XYCAD_PORT:'0'},windowsHide:true});
  t.after(()=>child.kill());
  return (await once(child.stdout,'data'))[0].toString().trim().split(/\s+/).at(-1);
}
const headers={'X-XY-Task':'local','X-Kind':'part','X-Format':'json'};
test('local tools, bending examples and task boundaries',async t=>{
  const url=await service(t);
  assert.match(await (await fetch(url)).text(),/XY 工程工作台/);
  for(const path of ['viewer','workbench.mjs','workbench.css','bending-calculator/index.html'])
    assert.equal((await fetch(url+path)).status,200);
  for(const scheme of Object.values(core.COPPER_SCHEMES)){
    core.calculateCopper(scheme.id,scheme.sample);
    for(const path of [scheme.image,scheme.resultImage])
      assert.equal((await fetch(new URL(path,url))).status,200,path);
  }
  const post=(h)=>fetch(url+'api/tasks',{method:'POST',headers:h,body:'{}'});
  assert.equal((await post({})).status,403);
  assert.equal((await post({...headers,Origin:'https://example.org'})).status,403);
  assert.equal((await post({...headers,'X-Format':'py'})).status,400);
  assert.equal((await fetch(url+'api/tasks/unknown')).status,404);
});
test('build, preview and remove a plate',{skip:!process.env.FREECAD_PYTHON,timeout:60000},async t=>{
  const url=await service(t);
  const body=await readFile(new URL('../examples/plate/input.json',import.meta.url));
  const res=await fetch(url+'api/tasks',{method:'POST',headers,body});
  const job=await res.json();
  assert.equal(res.status,201,job.error);
  assert.equal(job.summary.solids,1);
  assert.ok(Math.abs(job.summary.volume-(80*40-25*Math.PI)*5)<1e-5);
  const route=url+'api/tasks/'+job.id;
  const step=await (await fetch(route+'/model.step')).arrayBuffer();
  assert.ok(step.byteLength>500);
  const scene=await fetch(url+'api/preview',{method:'POST',body:step,headers:{'X-XYCAD-Format':'step','Content-Type':'application/octet-stream'}});
  assert.ok((await scene.json()).scene);
  assert.equal((await fetch(route+'/private.json')).status,404);
  assert.equal((await fetch(route,{method:'DELETE',headers})).status,200);
  assert.equal((await fetch(route+'/model.step')).status,404);
});
