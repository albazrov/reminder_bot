async function exportReading(frame) {
  const copy = frame.clone()
  try {
    const labels = copy.findAll(n=>n.type==='TEXT' && n.visible)
    const texts = labels.map(n=>({
      text:n.characters, x:n.absoluteTransform[0][2]-copy.absoluteTransform[0][2],
      y:n.absoluteTransform[1][2]-copy.absoluteTransform[1][2],
      w:n.width,h:n.height,font:n.fontName,size:n.fontSize,fill:n.fills[0],
      opacity:n.opacity,align:n.textAlignHorizontal,line:n.lineHeight,
      segments:n.getStyledTextSegments(['fontName','fontSize','fills'])
    }))
    if(!texts.length)throw Error('Нет текстовых слоёв в '+frame.name)
    // Keep auto-layout geometry unchanged.
    labels.forEach(n=>{n.opacity=0})
    const png=await copy.exportAsync({format:'PNG'})
    return {name:frame.name,w:frame.width,h:frame.height,texts,image:figma.base64Encode(png)}
  } finally {copy.remove()}
}
async function exportTemplate(id, name, tableName, height) {
  const frame = await figma.getNodeByIdAsync(id)
  if (!frame || frame.type !== 'FRAME' || frame.width !== 1920 || frame.height !== height)
    throw Error('Проверьте шаблон ' + name)
  const table = frame.children.find(n => n.name === tableName)
  if (!table) throw Error('Не найдена таблица ' + tableName)
  const labels = table.findAll(n => n.type === 'TEXT')
  const dates = labels.filter(n => n.fontName.style === 'Regular')
  const event = labels.find(n => n.fontName.style === 'Italic' && n.characters.trim())
  if (dates.length !== 5 || !event) throw Error('Изменилась структура ' + name)
  function style(n) {
    const paint = n.fills[0]
    if (paint.type !== 'SOLID' || n.fontName.family !== 'Kraskario') throw Error('Проверьте стиль ' + n.name)
    const rgb = ['r','g','b'].map(k => Math.round(paint.color[k]*255))
    return {x:n.absoluteTransform[0][2]-frame.absoluteTransform[0][2],
      y:n.absoluteTransform[1][2]-frame.absoluteTransform[1][2],
      w:n.width,h:n.height,size:n.fontSize,rgb}
  }
  const photo = frame.children.find(n => n.type === 'RECTANGLE' &&
    n.fills.some(p => p.type === 'IMAGE' && p.visible !== false))
  const gradients = frame.children.find(n => n.name === 'Group 9')
  if (!photo || !gradients || !photo.visible || !gradients.visible)
    throw Error('Проверьте фото и Group 9 в ' + frame.name)
  const copy = frame.clone()
  try {
    const original = frame.children
    const children = copy.children
    async function layer(nodes, opaque) {
      copy.fills = opaque ? frame.fills : []
      children.forEach((child,i) => {
        child.visible = original[i].visible && nodes.includes(original[i])
      })
      return figma.base64Encode(await copy.exportAsync({format:'PNG'}))
    }
    const foreground = original.filter(n => n !== photo && n !== gradients && n !== table)
    const layers = {
      photo: await layer([photo], true),
      gradients: await layer([gradients], false),
      foreground: await layer(foreground, false)
    }
    // Preserve Figma's native blending, masks and backdrop effects.
    if (name === 'slide') layers.background = await layer([photo, gradients], true)
    return {version:2,name,height,dates:dates.map(style).sort((a,b)=>a.y-b.y),
      event:style(event),layers}
  } finally { copy.remove() }
}
async function run(){
  const reading=figma.currentPage.selection.filter(n=>n.type==='FRAME' && /план.*чтени/i.test(n.name))
  figma.showUI(`<style>body{font:14px system-ui;padding:12px}a{color:#155a90}</style>
    <div>Экспорт фото и градиентов…</div>
    <a hidden download="nbc-layers.json">Сохранить слои обоих шаблонов</a>
    <script>
      onmessage=e=>{
        const link=document.querySelector('a')
        link.href=URL.createObjectURL(new Blob([JSON.stringify(e.data.pluginMessage)],{type:'application/json'}))
        document.querySelector('div').textContent='Готово · версия 2'
        if(e.data.pluginMessage.reading){
          link.download='nbc-reading.json'
          link.textContent='Сохранить планы чтения'
          document.querySelector('div').textContent='Шаблонов: '+e.data.pluginMessage.reading.length
        }
        link.hidden=false
      }
    </script>`,{width:320,height:110})
  if(reading.length){
    const frames=[]
    for(const frame of reading)frames.push(await exportReading(frame))
    figma.ui.postMessage({reading:frames})
    return
  }
  const data = [await exportTemplate('6871:2643','tg','Frame 9',1920),
                await exportTemplate('7123:2614','slide','Frame 10',1080)]
  figma.ui.postMessage(data)
}
run().catch(e=>figma.closePlugin(String(e)))
