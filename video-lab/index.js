import {Plugin} from '@opencode/plugin'
import {appendFileSync,existsSync,readFileSync,writeFileSync} from 'node:fs'
import {join} from 'node:path'
import {ack,decode,matrix,model,nativeBody,reserve,filesRequest,hosted} from './lab.mjs'
import {createHash} from 'node:crypto'

const root=process.env.ASTRA_LAB_DIR
const name=process.env.ASTRA_LAB_CASE
const dir=file=>join(root,file)
const save=(file,obj)=>writeFileSync(dir(file),JSON.stringify(obj),{flag:'wx'})
const log=record=>appendFileSync(dir('log.jsonl'),JSON.stringify({time:new Date().toISOString(),name,...record})+'\n')
const clean=value=>typeof value==='string'?value.replace(/(?:data:|sk-|Bearer |[a-z]+_[a-z0-9]{16})\S*/gi,'[redacted]').slice(0,500):undefined
const native=['nativeText','nativeTool','nativeRef','nativeVideo'].includes(name)
export default Plugin.define({id:'native-video-lab',async setup(ctx){
  if(!root || !name || !/^[a-zA-Z0-9]+$/.test(name)) throw Error('Missing laboratory settings')
  await ctx.session.hook('title',event=>{event.result='Video protocol'})
  await ctx.session.hook('retry',event=>{event.decision={retry:false}})
  await ctx.session.hook('context',event=>{
    if(!native){event.system.length=0;for(const k in event.tools) delete event.tools[k]}
  })
  await ctx.session.hook('http.request',async event=>{
    const req=event.request
    if(event.kind!=='primary'||req.method!=='POST'||req.url!=='https://api.xingchiapi.com/v1/responses') throw Error('Unexpected route')
    const raw=await req.clone().json()
    if(raw.model!==model || (name!=='control'&&!existsSync(dir('passed')))) throw Error('Missing control or unexpected model')
    const fileID=()=>JSON.parse(readFileSync(dir('uploaded.json'),'utf8')).id
    if(name==='upload'||name==='delete') {
      const data=name==='upload'?readFileSync(dir('synthetic.mp4')):fileID()
      event.request=filesRequest(req,name,data)
      save(name+'.sent',true)
      const hash=reserve(root,{name,sha256:createHash('sha256').update(data).digest('hex')})
      log({phase:'request',hash,method:event.request.method,endpoint:'files',bytes:name==='upload'?data.length:0})
      return
    }
    const turn=/turn[1-6]$/.test(name)?JSON.parse(readFileSync(dir(name+'.json'),'utf8')):null
    const body=native?nativeBody(raw,name):name==='hosted'?hosted(fileID()):turn?.body??matrix()[name]
    if(body?.model!==model) throw Error('Unknown case')
    const json=JSON.stringify(body)
    if(Buffer.byteLength(json)>32*1024*1024) throw Error('Request too large')
    save(name+'.sent',true)
    const hash=reserve(root,body)
    const tools=body.tools??[]
    const types=body.input.map(i=>i.type==='message'||!i.type?i.content?.map?.(c=>c.type)??i.type:i.type)
    log({phase:'request',hash,bytes:Buffer.byteLength(json),fields:Object.keys(body),store:body.store,stream:body.stream,reasoning:body.reasoning?.effort,choice:body.tool_choice,tools:[...new Set(tools.map(t=>t.type))],count:tools.length,types,coverage:turn?.coverage})
    if(name!=='nativeText') event.request=new Request(req,{body:json})
    save(name+'.body',body)
  })
  await ctx.session.hook('http.response',async event=>{
    const res=event.response
    const raw=await res.clone().text()
    const base={phase:'response',http:res.status,mime:res.headers.get('content-type'),bytes:Buffer.byteLength(raw)}
    if(name==='upload'||name==='delete') {
      let info
      try {info=JSON.parse(raw)} catch {info={}}
      if(name==='upload'&&res.ok&&info.id){hosted(info.id);save('uploaded.json',{id:info.id})}
      log({...base,receivedID:!!info.id,deleted:info.deleted===true||res.status===204,
        message:clean(info.error?.message??(raw.trim()==='404 page not found'?raw.trim():undefined)),usage:null})
      throw Error('End of Files observation')
    }
    let result
    try{result=decode(raw)}catch{log({...base,error:'unrecognized or incomplete response'});throw Error('No complete response')}
    const output=result.output??[]
    const answer=output.flatMap(i=>i.content??[]).filter(c=>c.type==='output_text').map(c=>c.text).join('').trim()
    const usage=result.usage
    const error=result.error
    const calls=output.filter(i=>['video_read_call','video_metadata_call'].includes(i.type))
    const record={...base,status:result.status,model:result.model,types:output.map(i=>i.type),answer:native?undefined:clean(answer),
      calls:calls.map(i=>({type:i.type,execution:i.execution,hasID:!!i.call_id,modalities:i.modalities,start:i.start_seconds,end:i.end_seconds})),
      fn:output.filter(i=>i.type==='function_call').map(i=>clean(i.name)),
      error:clean(error?.type),code:clean(error?.code),param:clean(error?.param),message:clean(error?.message),
      usage:usage?{input:usage.input_tokens,output:usage.output_tokens,cached:usage.input_tokens_details?.cached_tokens,reasoning:usage.output_tokens_details?.reasoning_tokens,total:usage.total_tokens}:null}
    log(record)
    if(name==='control'&&res.ok&&result.status==='completed'&&answer===ack) save('passed',true)
    if(res.ok&&result.status==='completed') save(name+'.result',{output,id:result.id})
    // Stop before the agent loop dispatches any ordinary tool or retries a JSON response as SSE.
    if(res.ok) throw Error('End of single HTTP observation')
  })
  save(name+'.ready',true)
}})
