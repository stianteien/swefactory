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
  workflow: () => req("GET", "/workflow"),
  factory: () => req("GET", "/factory"),
  setPaused: (paused) => req("POST", "/factory/pause", { paused }),
  tickets: () => req("GET", "/tickets"),
  ticket: (id) => req("GET", `/tickets/${id}`),
  create: (project_id, title, description, blocked_by) => req("POST", "/tickets", { project_id, title, description, blocked_by }),
  projects: () => req("GET", "/projects"),
  createProject: (name, repo, token) => req("POST", "/projects", { name, repo, token }),
  updateProject: (id, body) => req("PATCH", `/projects/${id}`, body),
  deleteProject: (id) => req("DELETE", `/projects/${id}`),
  decide: (tid, gid, decision, comment) => req("POST", `/tickets/${tid}/gates/${gid}`, { decision, comment }),
  answer: (rid, answer) => req("POST", `/runs/${rid}/answer`, { answer }),
  pr: (id) => req("GET", `/tickets/${id}/pr`),
  retry: (id) => req("POST", `/tickets/${id}/retry`),
  start: (id) => req("POST", `/tickets/${id}/start`),
  remove: (id) => req("DELETE", `/tickets/${id}`),
  setRush: (id, rush) => req("POST", `/tickets/${id}/rush`, { rush }),
  skipReview: (id, skip) => req("POST", `/tickets/${id}/skip-review`, { skip }),
  cancel: (id) => req("POST", `/tickets/${id}/cancel`),
};
