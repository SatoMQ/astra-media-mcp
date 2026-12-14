// Protocol functions are shared by the offline tests and the isolated CLI plugin.
import {createHash} from 'node:crypto'
import {writeFileSync} from 'node:fs'
import {join} from 'node:path'

export const model = 'gpt-6.3-astra'
export const question = 'Inspect the entire video with video_read. Request both frames at 2 fps and audio. Describe the colors and sound in order, including the times of any changes. Be concise.'
const text = value => ({type:'input_text',text:value})
const user = (...content) => [{role:'user',content}]
const reference = {type:'input_video_reference',execution:'client',video_id:'A'}
const tools = [{type:'video_read',execution:'client'}]
export const ack = 'VIDEO_TEST_OK'

export function matrix() {
  const control = {model,store:false,stream:true,include:['reasoning.encrypted_content'],input:user(text(`Reply only ${ack}. If a function named ping is available, call it once.`))}
  const fn = {type:'function',name:'ping',description:'Return a test acknowledgement.',parameters:{type:'object',properties:{},additionalProperties:false},strict:true}
  const video = {...control,tools,input:user(reference,text(question))}
  const {include,...withoutInclude} = video
  const {stream,...defaults} = withoutInclude
  const {store,...minimal} = defaults
  return {
    control, fn:{...control,tools:[fn]}, web:{...control,tools:[{type:'web_search'}]},
    client:{...control,tools},server:{...control,tools:[{type:'video_read',execution:'server'}]},
    video, reason:{...video,reasoning:{effort:'high'}}, include:withoutInclude,
    store:{...video,store:true},sync:{...video,stream:false},choice:{...video,tool_choice:'auto'},
    none:{...video,tool_choice:'none'},reverse:{...video,input:user(text(question),reference)},
    explicit:{...video,input:[{type:'message',...video.input[0]}]},
    defaults,minimal, mixed:{...video,tools:[fn,...tools]},
    sdk:{model,store:false,include,tools,parallel_tool_calls:false,input:user(text(question),{...reference,video_id:'clip'})},
    reference:{...control,input:video.input}, question:{...control,input:user(text(question))},
    webVideo:{...video,tools:[{type:'web_search'},...tools]},
    syncText:{...control,stream:false}, storedText:{...control,store:true},
    simple:{...control,input:user(text('Please reply exactly OK.'))},
    simpleTool:{...control,input:user(text('Please reply exactly OK.')),tools},
    recovery:{...control,input:user(text('Reply exactly SERVICE_OK.'))},
    toolSearch:{...control,tools:[{type:'tool_search'}]},
    sdkStream:{model,store:false,stream:true,include,tools,parallel_tool_calls:false,input:user(text(question),{...reference,video_id:'clip'})},
  }
}

export function continuation(row,step) {
  if (row.http!==200||row.status!=='completed'||!row.calls?.length||row.calls.some(c=>c.execution==='server')) return null
  if (step>=6) throw Error('Native video turn limit reached')
  if (row.calls.some(c=>!c.hasID)) throw Error('Missing call_id')
  return `turn${step+1}`
}

export function decode(raw) {
  if (raw.trimStart().startsWith('{')) return JSON.parse(raw)
  if(!/\r?\n\r?\n\s*$/.test(raw)) throw Error('incomplete SSE block')
  const items = []
  let result
  for (const block of raw.split(/\r?\n\r?\n/)) {
    const data = block.split(/\r?\n/).filter(s=>s.startsWith('data:')).map(s=>s.slice(5).trimStart()).join('\n')
    if (!data || data==='[DONE]') continue
    const event = JSON.parse(data)
    if (event.type==='response.output_item.done') items[event.output_index??items.length]=event.item
    if (['response.completed','response.failed','response.incomplete'].includes(event.type)) result=event.response
    if (event.type==='error') result={error:event.error??event}
  }
  if (!result) throw Error('Missing terminal event')
  if(items.length){
    const final=result.output??[]
    result.output=Array.from({length:Math.max(items.length,final.length)},(_,i)=>{
      const before=items[i],after=final[i]
      if(!before&&!after) throw Error('incomplete output')
      for(const k of ['type','id','call_id','video_id']) {
        if(before?.[k]!=null && after?.[k]!=null && before[k]!==after[k]) throw Error('conflict in SSE item')
      }
      return {...before,...Object.fromEntries(Object.entries(after??{}).filter(([,v])=>v!=null))}
    })
  }
  return result
}

export function stopBatch(row) {
  return row.http===200 ? row.status!=='completed'||!!row.error : row.http!==400||row.error!=='upstream_error'
}

export function checkDeletion(row) {
  if(!row.deleted||row.http<200||row.http>=300) throw Error('File deletion unconfirmed')
}

export function reserve(dir,body) {
  const json=JSON.stringify(body,(_,v)=>v && typeof v==='object' && !Array.isArray(v)
    ? Object.fromEntries(Object.entries(v).sort(([a],[b])=>a.localeCompare(b))) : v)
  const sha=createHash('sha256').update(json).digest('hex')
  writeFileSync(join(dir,sha+'.reserved'),'',{flag:'wx'})
  return sha
}

export function nativeBody(raw,kind) {
  const out=structuredClone(raw)
  if (kind==='nativeText') return out
  const msg=out.input.findLast(i=>i.role==='user')
  if (!Array.isArray(msg?.content)) throw Error('Unsupported OpenCode input')
  if(kind!=='nativeTool') msg.content.unshift(reference)
  if(kind!=='nativeRef') out.tools=[...(out.tools??[]),...tools]
  return out
}

function checkedID(id) {
  if (typeof id!=='string'||!/^file-[a-zA-Z0-9_-]{1,128}$/.test(id)) throw Error('Invalid file id')
  return id
}

export function hosted(id) {
  return {model,tools:[{type:'video_read',execution:'server'}],input:user(
    {type:'input_video_reference',execution:'server',file_id:checkedID(id)},text(question))}
}

export function filesRequest(req,kind,data) {
  if(req.url!=='https://api.xingchiapi.com/v1/responses') throw Error('Unexpected provider')
  const url=new URL('/v1/files',req.url)
  const headers=new Headers(req.headers)
  headers.delete('content-type')
  headers.delete('content-length')
  const opts={headers,redirect:'error',signal:req.signal}
  if(kind==='delete') return new Request(url.href+'/'+checkedID(data),{...opts,method:'DELETE'})
  if(kind!=='upload'||!Buffer.isBuffer(data)||!data.length||data.length>1024*1024) throw Error('Invalid upload')
  const form=new FormData()
  form.set('purpose','user_data')
  form.set('file',new Blob([data],{type:'video/mp4'}),'clip.mp4')
  return new Request(url,{...opts,method:'POST',body:form})
}

export function summarize(rows) {
  const hashes=new Set(),pending=new Set()
  const result={responses:0,files:0,completed:0,unknownUsage:0,tokens:{input:0,output:0,total:0,cached:0,reasoning:0}}
  for(const r of rows){
    if(r.phase==='request') {
      if(hashes.has(r.hash)||pending.has(r.name)) throw Error('duplicate request')
      hashes.add(r.hash)
      pending.add(r.name)
      if(r.endpoint==='files') result.files++
      else result.responses++
      continue
    }
    if(!pending.delete(r.name)) throw Error('Unpaired record')
    if(['upload','delete'].includes(r.name)) continue
    if(r.http===200 && r.status==='completed') result.completed++
    if(!Number.isFinite(r.usage?.total)) result.unknownUsage++
    else for (const k in result.tokens) result.tokens[k]+=r.usage[k]??0
  }
  if(pending.size) throw Error('incomplete journal')
  return result
}
