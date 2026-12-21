// Vercel Functions entrypoint: export the existing http.Server (Express + Socket.IO).
// Vercel invokes this server for every rewritten request, including /socket.io upgrades.
import server from "../server.js";

export default server;
