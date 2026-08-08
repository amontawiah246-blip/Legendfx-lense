const WebSocket = require('ws');
const ws = new WebSocket('wss://ws.derivws.com/websockets/v3?app_id=1089');
ws.on('open', () => {
  ws.send(JSON.stringify({ active_symbols: 'brief', product_type: 'basic' }));
});
ws.on('message', (data) => {
  const msg = JSON.parse(data);
  if (msg.active_symbols) {
    const symbols = msg.active_symbols.filter(s => s.symbol.includes('XAU') || s.symbol.includes('GOLD'));
    console.log(symbols);
  } else {
    console.log(msg);
  }
  ws.close();
});
