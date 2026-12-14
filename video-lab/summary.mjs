import {readFileSync} from 'node:fs'
import {summarize} from './lab.mjs'

const rows=readFileSync(process.argv[2],'utf8').trim().split(/\r?\n/).map(s=>JSON.parse(s))
console.log(JSON.stringify(summarize(rows),null,2))
console.table(rows.filter(r=>r.phase!=='request').map(({name,http,status,error,usage,calls})=>({
  name,http,status,error,tokens:usage?.total,videoCalls:calls?.length
})))
