const fs = require('fs');
let content = fs.readFileSync('server.ts', 'utf8');

// Add import at top
if (!content.includes("import YahooFinance from 'yahoo-finance2'")) {
  content = content.replace(
    'import express from \'express\';', 
    'import YahooFinance from \'yahoo-finance2\';\nimport express from \'express\';'
  );
}

// Find Promise.allSettled
const searchStr = `      const [engineResult, newsResult] = await Promise.allSettled([
        runPythonEngine(
          candlesByTF,
          asset,
          userAccountSize,
          userRiskPct,
          liveMidPrice,
          liveTick?.bid ?? null,
          liveTick?.ask ?? null,
          liveTick?.epoch ?? null
        ),
        fetchRSSNews(asset),
      ]);`;

const replaceStr = `      let yahooData = null;
      try {
        const yf = new YahooFinance({ suppressNotices: ['yahooSurvey'] });
        const [dxy, tnx] = await Promise.all([
          yf.quote('DX-Y.NYB'),
          yf.quote('^TNX')
        ]);
        yahooData = {
          dxy: dxy ? \`\${dxy.regularMarketPrice?.toFixed(2)} (\${dxy.regularMarketChangePercent > 0 ? '+' : ''}\${dxy.regularMarketChangePercent?.toFixed(2)}%)\` : 'Unavailable',
          tnx: tnx ? \`\${tnx.regularMarketPrice?.toFixed(3)}% (\${tnx.regularMarketChangePercent > 0 ? '+' : ''}\${tnx.regularMarketChangePercent?.toFixed(2)}%)\` : 'Unavailable'
        };
      } catch (err) {
        console.warn("Yahoo Finance fetch failed:", err.message);
      }

      const [engineResult, newsResult] = await Promise.allSettled([
        runPythonEngine(
          candlesByTF,
          asset,
          userAccountSize,
          userRiskPct,
          liveMidPrice,
          liveTick?.bid ?? null,
          liveTick?.ask ?? null,
          liveTick?.epoch ?? null
        ),
        fetchRSSNews(asset),
      ]);

      if (engineResult.status === 'fulfilled' && engineResult.value) {
        if (!engineResult.value._summary) engineResult.value._summary = {};
        if (!engineResult.value._summary.fundamental_intel) engineResult.value._summary.fundamental_intel = {};
        if (yahooData) {
          engineResult.value._summary.fundamental_intel.dxy_environment = {
            raw_fact: yahooData.dxy
          };
          engineResult.value._summary.fundamental_intel.yield_environment = {
            raw_fact: yahooData.tnx
          };
        }
      }`;

if (content.includes(searchStr)) {
  content = content.replace(searchStr, replaceStr);
  fs.writeFileSync('server.ts', content);
  console.log("Yahoo fix applied.");
} else {
  console.log("Could not find the Promise.allSettled block.");
}
