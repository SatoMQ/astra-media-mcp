import {test} from 'node:test'
import assert from 'node:assert/strict'
import {mkdtempSync,rmSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import * as lab from './lab.mjs'

test('control variations preserve the reference and change one field',()=>{
  const m=lab.matrix()
  for(const name of ['reason','include','store','sync','choice','reverse','explicit']) {
    const keys=new Set([...Object.keys(m.video),...Object.keys(m[name])])
    assert.equal([...keys].filter(k=>JSON.stringify(m.video[k])!==JSON.stringify(m[name][k])).length,1,name)
  }
  assert.equal(m.video.input[0].content[0].type,'input_video_reference')
  assert.equal(m.video.tools[0].execution,'client')
  assert.deepEqual(m.server.tools,[{type:'video_read',execution:'server'}])
  assert.equal(new Set(Object.values(m).map(JSON.stringify)).size,Object.keys(m).length)
})

test('SSE requires a terminal event and retains video calls from item.done',()=>{
  const item={type:'video_metadata_call',call_id:'call_88',execution:'client',video_id:'A'}
  const partial=`data: ${JSON.stringify({type:'response.output_item.done',output_index:0,item})}\r\n\r\n`
  assert.throws(()=>lab.decode(partial),/terminal/)
  const done='data: {"type":"response.completed","response":{"status":"completed","output":[],"usage":{"input_tokens":24}}}\n\n'
  assert.deepEqual(lab.decode(partial+done).output,[item])
  assert.equal(lab.decode('{"error":{"type":"upstream_error"}}').error.type,'upstream_error')
})

test('duplicate request blocked despite object key order',()=>{
  const dir=mkdtempSync(join(tmpdir(),'dedup-'))
  try {
    lab.reserve(dir,{a:1,b:2})
    assert.throws(()=>lab.reserve(dir,{b:2,a:1}),/EEXIST/)
  }finally{rmSync(dir,{recursive:true})}
})

test('native body keeps OpenCode tools, history and generated fields',()=>{
  const raw={input:[{role:'system',content:'rules'},{role:'user',content:[{type:'input_text',text:'video'}]}],tools:[{type:'function',name:'read'}],prompt_cache_key:'local',max_output_tokens:2500}
  const result=lab.nativeBody(raw,'nativeVideo')
  assert.deepEqual(result.tools,[...raw.tools,{type:'video_read',execution:'client'}])
  assert.equal(result.input[1].content[0].video_id,'A')
  assert.equal(result.input[1].content[1].text,'video')
  assert.deepEqual(result.input[0],raw.input[0])
  assert.equal(result.max_output_tokens,2500)
  assert.equal(raw.input[1].content.length,1)
})

test('Files upload is limited to same provider and returns a valid hosted request',async()=>{
  const req=new Request('https://api.xingchiapi.com/v1/responses',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})
  const upload=lab.filesRequest(req,'upload',Buffer.from('sample'))
  assert.equal(upload.url,'https://api.xingchiapi.com/v1/files')
  const form=await upload.formData()
  assert.equal(form.get('purpose'),'user_data')
  assert.equal(form.get('file').name,'clip.mp4')
  assert.equal(await form.get('file').text(),'sample')
  assert.throws(()=>lab.filesRequest(req,'delete','../other'))
  assert.throws(()=>lab.filesRequest(new Request('https://example.org/'),'upload',Buffer.from('sample')))
  const hosted=lab.hosted('file-x')
  assert.equal(hosted.input[0].content[0].file_id,'file-x')
  assert.deepEqual(hosted.tools,[{type:'video_read',execution:'server'}])
  assert.equal(lab.filesRequest(req,'delete','file-x').method,'DELETE')
})

test('stop after six continuations, any error, hosted read or non-video response',()=>{
  const call={type:'video_read_call',execution:'client',hasID:true}
  const row={http:200,status:'completed',calls:[call]}
  assert.equal(lab.continuation(row,0),'turn1')
  assert.equal(lab.continuation(row,5),'turn6')
  assert.throws(()=>lab.continuation(row,6),/limit/)
  assert.equal(lab.continuation({...row,calls:[{...call,execution:'server'}]},0),null)
  assert.equal(lab.continuation({...row,http:400},0),null)
  assert.equal(lab.continuation({...row,calls:[]},0),null)
})

test('report excludes failed SSE and unknown usage from confirmed totals',()=>{
  const rows=[{phase:'request',name:'ok',hash:'1'},
    {phase:'response',name:'ok',status:'completed',http:200,usage:{input:12,output:7,total:19,cached:2}},
    {phase:'request',name:'fail',hash:'2'},
    {phase:'response',name:'fail',status:'failed',http:200,usage:null},
    {phase:'request',name:'timeout',hash:'3'},
    {phase:'transport',name:'timeout',error:'ETIMEDOUT'},
    {phase:'request',name:'upload',hash:'4',endpoint:'files'},
    {phase:'response',name:'upload',http:404}]
  const summary=lab.summarize(rows)
  assert.equal(summary.responses,3)
  assert.equal(summary.files,1)
  assert.equal(summary.completed,1)
  assert.equal(summary.unknownUsage,2)
  assert.deepEqual(summary.tokens,{input:12,output:7,total:19,cached:2,reasoning:0})
  assert.throws(()=>lab.summarize(rows.slice(0,-1)),/incomplete/)
  assert.throws(()=>lab.summarize([...rows,...rows]),/duplicate/)
})

test('partial final event cannot drop or change a completed call ID',()=>{
  const call={type:'video_read_call',id:'vrc_7',call_id:'call_original',video_id:'A'}
  const part=`data: ${JSON.stringify({type:'response.output_item.done',output_index:0,item:call})}\n\n`
  const end=item=>`data: ${JSON.stringify({type:'response.completed',response:{status:'completed',output:[item]}})}\n\n`
  assert.equal(lab.decode(part+end({type:call.type})).output[0].call_id,'call_original')
  assert.throws(()=>lab.decode(part+end({...call,call_id:'fc_changed'})),/conflict/)
  assert.throws(()=>lab.decode(part+end(call).trimEnd()),/terminal|incomplete/)
})

test('failed SSE and missing deletion confirmation stop the run',()=>{
  assert.equal(lab.stopBatch({http:200,status:'failed'}),true)
  assert.equal(lab.stopBatch({http:200,status:'incomplete'}),true)
  assert.equal(lab.stopBatch({http:200,error:'invalid_request'}),true)
  assert.equal(lab.stopBatch({http:400,error:'upstream_error'}),false)
  assert.throws(()=>lab.checkDeletion({http:200,deleted:false}),/deletion/)
  assert.throws(()=>lab.checkDeletion({http:403,deleted:true}),/deletion/)
  lab.checkDeletion({http:204,deleted:true})
})
