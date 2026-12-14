import {existsSync,mkdirSync,copyFileSync,readFileSync,appendFileSync,writeFileSync,rmSync} from 'node:fs'
import {join,resolve} from 'node:path'
import {spawnSync} from 'node:child_process'
import {matrix,question,continuation,stopBatch,checkDeletion} from './lab.mjs'
const root=resolve(process.env.ASTRA_LAB_DIR??join(process.env.LOCALAPPDATA,'Temp','opencode','astra-video-20261214'))
const path=file=>join(root,file)
const cases=process.argv.slice(2)
const extra=['nativeText','nativeRef','nativeVideo','nativeTool','upload','hosted','delete']
if(!cases.length||cases.length>32||cases.some(n=>!Object.hasOwn(matrix(),n)&&!extra.includes(n))) throw Error('Invalid case list')
const plugin=path('.opencode/plugins/video-lab')
const exe=process.env.OPENCODE_LAB_EXE??join(process.env.APPDATA,'npm','node_modules','@opencode','cli','bin','opencode.exe')
if(!existsSync(exe)) throw Error('Set OPENCODE_LAB_EXE to the installed OpenCode executable')
mkdirSync(plugin,{recursive:true})
for(const file of ['index.js','lab.mjs']) copyFileSync(join(import.meta.dirname,file),join(plugin,file))
if(!existsSync(path('node_modules/@opencode/plugin'))){
  copyFileSync(join(import.meta.dirname,'package.json'),path('package.json'))
  const install=spawnSync('npm.cmd',['install','--ignore-scripts','--no-fund','--no-audit'],{cwd:root,shell:true,stdio:'inherit'})
  if(install.status!==0) throw Error('Missing plugin dependency')
}
const py=process.env.ASTRA_LAB_PYTHON??join(import.meta.dirname,'../.venv/Scripts/python.exe')
function send(name){
  if(existsSync(path(name+'.sent'))) throw Error('Already attempted '+name)
  if(name!=='control'&&!existsSync(path('passed'))) throw Error('Text control required')
  if(name==='upload') {
    const fixture=spawnSync(py,['video_lab.py','--fixture'],{cwd:join(import.meta.dirname,'..')})
    if(fixture.status!==0||fixture.stdout?.toString('ascii',4,8)!=='ftyp') throw Error('Failed to generate MP4')
    writeFileSync(path('synthetic.mp4'),fixture.stdout,{flag:'wx'})
  }
  const run=spawnSync(exe,['run','--standalone','--title','VideoLab','--model','xingchiapi/gpt-6.3-astra',question+' Do not use any other tools.'],{
    cwd:root,timeout:315000,encoding:'utf8',env:{...process.env,ASTRA_LAB_DIR:root,ASTRA_LAB_CASE:name}})
  const row=existsSync(path('log.jsonl')) && JSON.parse(readFileSync(path('log.jsonl'),'utf8').trim().split('\n').at(-1))
  if(row?.name!==name||row.phase!=='response') {
    if(row?.name===name) appendFileSync(path('log.jsonl'),JSON.stringify({time:new Date().toISOString(),name,phase:'transport',error:run.error?.code??'no_response',usage:null})+'\n')
    throw Error('Missing HTTP observation for '+name+' (plugin ready='+existsSync(path(name+'.ready'))+') '+run.stderr?.slice(0,160).replace(/(?:sk-|Bearer |data:)\S+/gi,'[redacted]'))
  }
  console.log(name,row.http,row.status,row.types,row.error,row.message,row.usage?.total)
  return row
}

for(const name of cases) {
  const temporary=[name]
  try {
  let row=send(name)
  if(name==='recovery'&&row.answer!=='SERVICE_OK') break
  if(name==='upload') {
    if(!row.receivedID) break
    temporary.push('hosted')
    try {send('hosted')} finally {checkDeletion(send('delete'));rmSync(path('uploaded.json'),{force:true})}
    break
  }
  if(row.calls?.length) {
    let step=0
    const accepted=[]
    for(let next; (next=continuation(row,step));) {
      step++
      next=name+next
      temporary.push(next)
      const prep=spawnSync(py,['video_lab.py',root,row.name,String(step),name],{cwd:join(import.meta.dirname,'..'),maxBuffer:34*1024*1024,timeout:60000})
      if(prep.status!==0) throw Error('Local tool failed: '+prep.stderr?.toString().slice(-200))
      const {body,references,coverage}=JSON.parse(prep.stdout)
      writeFileSync(path(next+'.refs'),JSON.stringify(references),{flag:'wx'})
      writeFileSync(path(next+'.json'),JSON.stringify({body,coverage}),{flag:'wx'})
      row=send(next)
      if(row.status==='completed' && !row.error) accepted.push(...coverage)
    }
    if(row.status==='completed' && !row.error && row.answer && !row.calls.length) {
      const check=spawnSync(py,['video_lab.py','--verify'],{cwd:join(import.meta.dirname,'..'),encoding:'utf8',input:JSON.stringify({answer:row.answer,coverage:accepted})})
      if(check.status!==0) throw Error('Answer check failed')
      writeFileSync(path(name+'.assessment.json'),check.stdout,{flag:'wx'})
      console.log('Local fixture check',check.stdout)
    }
    break
  }
  if(stopBatch(row)) break
  } finally {
    for(const item of temporary) for(const suffix of ['.body','.result','.refs',...(item.endsWith('turn1')||/turn[2-6]$/.test(item)?['.json']:[])]) rmSync(path(item+suffix),{force:true})
    if(name==='upload') rmSync(path('synthetic.mp4'),{force:true})
  }
}
