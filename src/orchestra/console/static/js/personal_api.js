// The personal service's routes the personal console uses (T-095). Same token handling and
// `console` entry header as the project console (api.js); the token never enters a URL.

import { ApiFailure, failureOf, headers } from "./api.js";

const PREFIX = "/api/v1";

async function json(method, path, body) {
  const init = { method, headers: headers() };
  if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers["Content-Type"] = "application/json";
  }
  let response;
  try {
    response = await fetch(`${PREFIX}${path}`, init);
  } catch (err) {
    throw new ApiFailure(`无法连接个人服务：${err?.message || err}。确认它仍在运行（orchestra service status）`, {
      code: "network",
    });
  }
  if (!response.ok) throw await failureOf(response);
  return response.json();
}

const id = (value) => encodeURIComponent(value);

export const personalApi = {
  /** Every personal request, newest first: ids, statuses, models and lengths, no text. */
  asks: () => json("GET", "/asks"),
  /** One request in full: message, working directory, answer, models, refusals. */
  ask: (askId) => json("GET", `/asks/${id(askId)}`),
  cancel: (askId) => json("POST", `/asks/${id(askId)}:cancel`),
  models: () => json("GET", "/models"),
  setDefault: (vendor, body) => json("PUT", `/models/defaults/${id(vendor)}`, body),
  resetDefault: (vendor) => json("DELETE", `/models/defaults/${id(vendor)}`),
  service: () => json("GET", "/service/status"),
  stop: (confirmRunning) => json("POST", "/service:stop", { confirm_running: Boolean(confirmRunning) }),
};
