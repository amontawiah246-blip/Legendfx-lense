import YahooFinance from 'yahoo-finance2';
async function test() {
  const yahooFinance = new YahooFinance();
  try {
    const result = await yahooFinance.quote('AAPL');
    console.log(result.regularMarketPrice);
  } catch(e) {
    console.log(e);
  }
}
test();
