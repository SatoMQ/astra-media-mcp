import test from 'node:test'
import assert from 'node:assert/strict'
import {join} from 'node:path'
import {createHash} from 'node:crypto'
import {readFileSync, existsSync} from 'node:fs'
import {pathToFileURL} from 'node:url'

// Run with Node --permission --allow-fs-read=* (no sockets or subprocesses).
const root = process.env.ASTRA_OC_LAB || join(process.env.LOCALAPPDATA, 'Temp/opencode/astra-video-20261214')
const load = name => import(pathToFileURL(join(root,'node_modules',name+'.js')))
const {Effect, Schema} = await load('effect/dist/index')
const {Message, LLMRequest} = await load('@opencode/ai/dist/index')
const entry = new URL('../desktop/index.js', import.meta.url)
const plugin = existsSync(entry) ? (await import(entry)).default : null
const model = {id:'gpt-6.3-astra', providerID:'xingchiapi'}
const baseURL = 'https://api.xingchiapi.com/v1'
const name = 'astra-media_video_view'
const wav = 'data:audio/wav;base64,UklGRiYAAABXQVZFZm10IBAAAAABAAEAgD4AAAB9AAACABAAZGF0YQIAAAAAAA=='
const image = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
const content = [
  {type:'text',text:JSON.stringify({source_ref:'test',frames:[{seconds:0.25}],audio:{sample_rate:16000}})},
  {type:'text',text:'Frame PTS 0.25 s'}, {type:'file',mime:'image/png',uri:image},
  {type:'text',text:'Audio from 0.25 s'}, {type:'file',mime:'audio/wav',uri:wav},
]
function history(value=content, id='one') {
  return [Message.user('inspect'), Message.assistant([
    {type:'tool-call',name,id,input:{}}, {type:'tool-call',name:'other',id:`b-${id}`,input:{}}
  ]), Message.tool({name,id,result:{type:'content',value}}),
  Message.tool({name:'other',id:`b-${id}`,result:'unrelated',resultType:'text'})]
}
async function serialize(messages, adapter='openai-compatible') {
  const provider = await load(`@opencode/ai/dist/providers/${adapter}/responses`)
  const m = provider.model(model.id,{baseURL,apiKey:'offline-dummy',body:{store:false}})
  assert.equal(m.route.endpoint.baseURL, baseURL)
  const request = new LLMRequest({model:m, messages, system:[], tools:[], providerOptions:{store:false}})
  const codec = m.route.body
  const body = await Effect.runPromise(codec.from(request))
  return Schema.encodeSync(codec.schema)(body)
}
async function hooks() {
  const callbacks = {}
  await plugin?.setup({session:{hook:(key,fn)=>{callbacks[key]=fn}}})
  return callbacks
}
async function prepare(callbacks,messages,sessionID='s') {
  const event = {model, sessionID, messages, tools:{[name]:{}},system:[]}
  await callbacks.context?.(event)
  const raw = await serialize(event.messages)
  const request = new Request(baseURL+'/responses',{method:'POST',headers:{'x-test':'preserved'},body:JSON.stringify(raw)})
  return {model,sessionID,kind:'primary',request}
}
async function send(callbacks,event) {
  await callbacks['http.request']?.(event)
  assert.equal(event.request.headers.get('x-test'),'preserved')
  assert.equal(event.request.url,baseURL+'/responses')
  return event.request.clone().json()
}
for (const adapter of ['openai','openai-compatible']) {
  test(`2.0.20 ${adapter} baseline`,async()=>{
    const raw = await serialize(history(),adapter)
    const out = raw.input.find(i=>i.type==='function_call_output').output
    assert.deepEqual(out.filter(x=>x.type!=='input_text').map(x=>x.type),['input_image','input_file'])
    assert.equal(out.at(-1).file_data,wav)
  })
}
test('mixed media after all sibling results, original history replayable, no input_file',async()=>{
  const callbacks = await hooks()
  const messages = history()
  const original = JSON.stringify(messages)
  for (let pass=0;pass<2;pass++) {
    const event = await prepare(callbacks,messages)
    const raw = await event.request.clone().json()
    const body = await send(callbacks,event)
    assert.equal(JSON.stringify(messages),original)
    assert.equal(body.store,false)
    assert.equal(body.stream,true)
    assert.equal(body.input.at(-1).role,'user')
    assert.deepEqual(body.input.slice(-3,-1).map(i=>i.call_id),['one','b-one'])
    const parts = body.input.at(-1).content
    assert.equal(parts.find(i=>i.type==='input_audio').audio_url,wav)
    assert.equal(parts.find(i=>i.type==='input_image').image_url,image)
    assert.match(parts[0].text,/one/)
    assert.match(parts[parts.findIndex(i=>i.type==='input_image')-1].text,/0\.25/)
    for (const item of [raw,body]) assert.doesNotMatch(JSON.stringify(item),/input_file/)
    assert.equal(JSON.stringify(body).split(wav).length,2)
  }
})
test('overlapping requests, session isolation, no mutation of ordinary turns',async()=>{
  const c=await hooks()
  const first=await prepare(c,history(),'s1')
  const second=await prepare(c,history([{type:'text',text:'{"frames":[{}],"audio":null}'},...content.slice(1,3)]),'s2')
  const plain=await prepare(c,[Message.user('hello')],'s3')
  const before=plain.request
  await send(c,plain)
  assert.equal(before,plain.request)
  const frames=await send(c,second)
  assert.doesNotMatch(JSON.stringify(frames),/input_audio/)
  assert.match(JSON.stringify(frames),/input_image/)
  assert.match(JSON.stringify(await send(c,first)),/input_audio/)
})
test('a new user turn cannot reattach historical WAVs even after a cold start',async()=>{
  const c=await hooks()
  const messages=[...history(),Message.assistant('seen'),Message.user('continue')]
  const body=await send(c,await prepare(c,messages))
  assert.equal(body.input.filter(i=>i.content?.some?.(p=>p.type==='input_audio')).length,0)
  assert.doesNotMatch(JSON.stringify(body),/base64|Binary resource content/)
  assert.match(JSON.stringify(body),/omitted/)
})
test('a later tool step carries only new media, including explicit reinspection',async()=>{
  const c=await hooks()
  const body=await send(c,await prepare(c,[...history(),...history(content,'two').slice(1)]))
  const pages=body.input.filter(i=>i.content?.some?.(p=>p.type==='input_audio'))
  assert.equal(pages.length,1)
  assert.match(pages[0].content[0].text,/two/)
})
test('retains newest pages and reports omissions',async()=>{
  const c=await hooks()
  const messages=Array.from({length:15},(_,i)=>history(content,String(i))).flat()
  const body=await send(c,await prepare(c,messages))
  const pages=body.input.filter(i=>i.content?.some?.(p=>p.type==='input_audio'))
  assert.ok(pages.length>0 && pages.length<=6)
  assert.match(pages.at(-1).content[0].text,/14/)
  assert.match(JSON.stringify(body),/omitted/)
})
test('the model sees aggregate page limits before requesting concurrent windows',async()=>{
  const c=await hooks()
  const event={model,sessionID:'s',messages:[Message.user('inspect')],tools:{[name]:{}},system:[]}
  await c.context(event)
  assert.match(JSON.stringify(event.system),/48 frames/)
  assert.match(JSON.stringify(event.system),/6 pages/)
})
test('missing JPEG or WAV suppresses the whole page, with an explanation', async()=>{
  const c=await hooks()
  for (const idx of [2,4]) {
    const body=await send(c,await prepare(c,history(content.filter((_,i)=>i!==idx))))
    assert.match(body.input.at(-2).output,/incomplete page/)
    assert.doesNotMatch(JSON.stringify(body),/input_image|input_audio|input_file/)
  }
})
test('an oversized page is omitted before reaching the serializer', async()=>{
  const c=await hooks()
  const page=content.slice()
  page[2]={...page[2],uri:image+'A'.repeat(12*1024*1024)}
  const body=await send(c,await prepare(c,history(page)))
  assert.match(body.input.at(-2).output,/context budget/)
  assert.ok(JSON.stringify(body).length<2048)
})
test('retries preserve media and a missing function result is rejected',async()=>{
  const c=await hooks()
  const event=await prepare(c,history())
  const copy={...event,request:event.request.clone()}
  const body=await event.request.clone().json()
  assert.deepEqual(await send(c,event),await send(c,copy))
  body.input=body.input.filter(i=>i.call_id!=='one')
  const request=new Request(event.request.url,{method:'POST',body:JSON.stringify(body)})
  await assert.rejects(c['http.request']({...event,request}),/Missing video_view/)
})
test('expired media cannot silently turn into a manifest-only retry',async()=>{
  const c=await hooks()
  const event=await prepare(c,history())
  await prepare(c,[Message.user('unrelated')])
  const body=await send(c,event)
  assert.match(body.input.at(-2).output,/omitted/)
})
test('a cold desktop waits for MCP registration only for video prompts',async()=>{
  let calls=0
  const c={}
  const ctx={session:{hook:(key,fn)=>{c[key]=fn}},tool:{list:async()=>++calls>1?[{id:name}]:[]}}
  await plugin.setup(ctx)
  await c.prompt?.({prompt:{text:'review a change'}})
  assert.equal(calls,0)
  await c.prompt?.({prompt:{text:'Посмотри C:/media/test.MP4 и проверь звук'}})
  assert.equal(calls,2)
})
test('other models never receive the page or its tool, unexpected destinations fail',async()=>{
  const c=await hooks()
  const other={model:{...model,providerID:'other'},tools:{[name]:{}},messages:history()}
  await c.context(other)
  assert.ok(!(name in other.tools))
  assert.doesNotMatch(JSON.stringify(other.messages),/base64/)
  const event=await prepare(c,history())
  event.request=new Request('https://example.invalid/responses',{method:'POST',body:'{}'})
  await assert.rejects(c['http.request'](event),/Unexpected Astra video route/)
})
test('real stdio page reaches the HTTP body byte-for-byte',{skip:!process.env.ASTRA_STDIO_PAGE}, async()=>{
  const page=JSON.parse(readFileSync(process.env.ASTRA_STDIO_PAGE,'utf8'))
  const c=await hooks()
  const body=await send(c,await prepare(c,history(page)))
  const parts=body.input.at(-1).content
  const media=parts.filter(p=>p.image_url||p.audio_url)
  assert.ok(media.length>=3)
  assert.equal(media.at(-1).type,'input_audio')
  assert.deepEqual(media.slice(0,-1).map(p=>p.image_url),page.filter(p=>p.mime==='image/jpeg').map(p=>p.uri))
  const audio=Buffer.from(media.at(-1).audio_url.split(',')[1],'base64')
  assert.equal(createHash('sha256').update(audio).digest('hex'),JSON.parse(page[0].text).audio.sha256)
  assert.doesNotMatch(JSON.stringify(body),/input_file/)
  const manifest=JSON.parse(page[0].text)
  manifest.audio.sha256='0'.repeat(64)
  page[0].text=JSON.stringify(manifest)
  const corrupted=await send(c,await prepare(c,history(page)))
  assert.match(corrupted.input.at(-2).output,/omitted/)
  assert.doesNotMatch(JSON.stringify(corrupted),/input_audio|Binary resource content/)
})
