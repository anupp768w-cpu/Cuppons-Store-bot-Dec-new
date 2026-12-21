// Binance relay: forwards /sapi/* requests to api.binance.com from a Singapore server.
// Only the read-only Pay history / deposit endpoints are allowed, so the relay cannot be abused for anything else.
export const config = { runtime: "nodejs" };

const ALLOWED = ["/sapi/v1/pay/transactions", "/sapi/v1/capital/deposit/address", "/sapi/v1/capital/deposit/hisrec", "/api/v3/ticker/price"];

export default async function handler(req, res) {
  const url = new URL(req.url, "http://x");
  const path = url.searchParams.get("__p") || url.pathname;
  url.searchParams.delete("__p");
  if (!ALLOWED.includes(path)) return res.status(404).json({ error: "not allowed" });
  const target = `https://api.binance.com${path}?${url.searchParams.toString()}`;
  const r = await fetch(target, { headers: { "X-MBX-APIKEY": req.headers["x-mbx-apikey"] || "" } });
  res.status(r.status).setHeader("content-type", "application/json").send(await r.text());
}
