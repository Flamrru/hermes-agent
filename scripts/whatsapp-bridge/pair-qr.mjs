import { makeWASocket, useMultiFileAuthState, fetchLatestBaileysVersion } from '@whiskeysockets/baileys';
import { execFileSync } from 'child_process';
import path from 'path';

const SESSION_DIR = path.join(process.env.HOME, '.hermes', 'whatsapp', 'session');
const QR_PNG = path.join(process.env.HOME, '.hermes', 'whatsapp', 'pair-qr.png');

const logger = { level: 'silent', trace(){}, debug(){}, info(){}, warn(){}, error(){}, fatal(){}, child(){ return logger; } };

async function start() {
  const { state, saveCreds } = await useMultiFileAuthState(SESSION_DIR);
  const { version } = await fetchLatestBaileysVersion();
  const sock = makeWASocket({
    version, auth: state, logger,
    printQRInTerminal: false,
    browser: ['Hermes Agent', 'Chrome', '120.0'],
    syncFullHistory: false,
    markOnlineOnConnect: false,
    getMessage: async () => ({ conversation: '' }),
  });
  sock.ev.on('creds.update', saveCreds);
  sock.ev.on('connection.update', (u) => {
    const { connection, qr, lastDisconnect } = u;
    if (qr) {
      try {
        execFileSync('qrencode', ['-s', '8', '-m', '2', '-o', QR_PNG, qr]);
        console.log('QR_PNG_WRITTEN ' + Date.now());
      } catch (e) { console.log('QR_ERR ' + e.message); }
    }
    if (connection === 'open') {
      console.log('PAIRED_OK');
      setTimeout(() => process.exit(0), 1500);
    }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode;
      if (code === 515 || code === 428) { console.log('RECONNECT ' + code); setTimeout(start, 1000); }
      else if (code === 401) { console.log('LOGGED_OUT'); process.exit(1); }
      else { console.log('CLOSED ' + code); setTimeout(start, 2000); }
    }
  });
}
start();
