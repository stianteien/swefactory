async function req(method, path, body) {
  const r = await fetch(`/api${path}`, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!r.ok) throw new Error((await r.text()) || r.statusText);
  return r.json();
}

export const api = {
  workflows: () => req("GET", "/workflows"),
  factory: () => req("GET", "/factory"),
  setPaused: (paused) => req("POST", "/factory/pause", { paused }),
  tickets: () => req("GET", "/tickets"),
  ticket: (id) => req("GET", `/tickets/${id}`),
  create: (project_id, title, description, blocked_by) => req("POST", "/tickets", { project_id, title, description, blocked_by }),
  projects: () => req("GET", "/projects"),
  createProject: (name, repo, token, workflow) => req("POST", "/projects", { name, repo, token, workflow }),
  updateProject: (id, body) => req("PATCH", `/projects/${id}`, body),
  deleteProject: (id) => req("DELETE", `/projects/${id}`),
  decide: (tid, gid, decision, comment) => req("POST", `/tickets/${tid}/gates/${gid}`, { decision, comment }),
  answer: (rid, answer) => req("POST", `/runs/${rid}/answer`, { answer }),
  pr: (id) => req("GET", `/tickets/${id}/pr`),
  retry: (id, text) => req("POST", `/tickets/${id}/retry`, { text: text || "" }),
  message: (id, text) => req("POST", `/tickets/${id}/messages`, { text }),
  start: (id) => req("POST", `/tickets/${id}/start`),
  remove: (id) => req("DELETE", `/tickets/${id}`),
  setRush: (id, rush) => req("POST", `/tickets/${id}/rush`, { rush }),
  skipReview: (id, skip) => req("POST", `/tickets/${id}/skip-review`, { skip }),
  // files are sent as the raw request body (no multipart)
  upload: async (id, file) => {
    const r = await fetch(`/api/tickets/${id}/files/upload?path=${encodeURIComponent(file.name)}`, { method: "PUT", body: file });
    if (!r.ok) throw new Error((await r.text()) || r.statusText);
  },
  removeFile: (id, path) => req("DELETE", `/tickets/${id}/files?path=${encodeURIComponent(path)}`),
  cancel: (id) => req("POST", `/tickets/${id}/cancel`),
};
