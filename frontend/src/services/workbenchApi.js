export async function workbenchRequest(path, token, method = 'GET', body, signal) {
  const headers = { Accept: 'application/json' }
  if (token) headers.Authorization = `Bearer ${token}`
  const isFileUpload = body instanceof FormData
  if (body !== undefined && !isFileUpload) headers['Content-Type'] = 'application/json'
  const response = await fetch(`/api${path}`, {
    method,
    headers,
    signal,
    body: isFileUpload || body === undefined ? body : JSON.stringify(body),
  })
  const contentType = response.headers.get('content-type') || ''
  const result = contentType.includes('application/json') ? await response.json() : null
  if (!response.ok) {
    const detail = result?.detail
    const message = typeof detail === 'string' ? detail
      : Array.isArray(detail) ? detail.map(item => item.msg).join('。')
      : `请求失败（HTTP ${response.status}）`
    throw Object.assign(new Error(message), { status: response.status })
  }
  if (response.status === 204) return null
  if (result === null) throw new Error('工作台 API 返回了非 JSON 响应，请检查服务配置。')
  return result
}

export async function workbenchFile(path, token, signal) {
  const response = await fetch(`/api/workbench${path}`, {
    headers: { Authorization: `Bearer ${token}` }, signal,
  })
  if (!response.ok) throw new Error(`文件请求失败（HTTP ${response.status}）`)
  return response.blob()
}

export async function downloadReport(reportId, version, token) {
  const response = await fetch(`/api/workbench/reports/${encodeURIComponent(reportId)}/download`, {
    headers: { Authorization: `Bearer ${token}` },
  })
  if (!response.ok) throw new Error(`报告下载失败（HTTP ${response.status}）`)
  const url = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = url
  link.download = `report-v${version}.md`
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export async function* reportJobStream(jobId, token, signal) {
  const response = await fetch(`/api/progress/jobs/${encodeURIComponent(jobId)}`, {
    headers: { Accept: 'text/event-stream', Authorization: `Bearer ${token}` },
    signal,
  })
  if (!response.ok || !response.body) throw new Error('任务进度流暂时不可用。')

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) return
      buffer += decoder.decode(value, { stream: true })
      const events = buffer.split(/\r?\n\r?\n/)
      buffer = events.pop()
      for (const event of events) {
        const lines = event.split(/\r?\n/)
        const type = lines.find(line => line.startsWith('event:'))?.slice(6).trim()
        if (type === 'fallback') return
        const data = lines.filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
        if (data && ['snapshot', 'progress'].includes(type)) yield JSON.parse(data)
      }
    }
  } finally {
    await reader.cancel().catch(() => {})
  }
}
