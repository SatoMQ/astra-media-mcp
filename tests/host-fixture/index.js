// Isolated host test only. Wait for cold MCP startup before the tool snapshot.
import {writeFileSync} from 'node:fs'
import {join} from 'node:path'
import assert from 'node:assert/strict'

export default {
  id:'astra-offline-fixture',
  async setup(ctx) {
    const folder=process.env.ASTRA_FIXTURE_DIR
    assert.ok(folder)
    if (process.env.ASTRA_BASELINE==='1') await ctx.session.hook('prompt',async()=>{
      const deadline=Date.now()+15000
      while (Date.now()<deadline) {
        if ((await ctx.tool.list()).some(t=>t.id==='astra-media_video_view')) return
        await new Promise(resolve=>setTimeout(resolve,100))
      }
    })
    await ctx.session.hook('title',e=>{e.result='Offline test'})
    await ctx.session.hook('retry',e=>{e.decision={retry:false}})
    await ctx.session.hook('http.request',e=>{
      assert.equal(e.request.url,process.env.ASTRA_FIXTURE_URL+'/responses')
    })
    await ctx.session.hook('context',event=>{
      const part=event.messages.flatMap(m=>m.content).find(p=>p.name==='astra-media_video_view' && p.type!=='tool-call')
      if (!part) return
      const audio=part.result?.value?.at(-1)
      if (audio?.type==='text') writeFileSync(join(folder,'shape.json'),JSON.stringify(audio))
      if (Array.isArray(part.result?.value)) writeFileSync(join(folder,'page.json'),JSON.stringify(part.result.value))
    })
  },
}
