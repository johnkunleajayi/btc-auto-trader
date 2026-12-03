import { BitcoinCoin } from './BitcoinCoin'
import './landing.css'

const sections = [
  ['home', 'Home'], ['how-it-works', 'How It Works'], ['features', 'Features'],
  ['insights', 'Bitcoin Insights'], ['security', 'Security'],
]

const steps = [
  ['Sign in securely', 'Open the private dashboard through Google sign-in.'],
  ['Set authorized capital', 'Choose the maximum amount the paper engine can commit.'],
  ['Allocate across five slots', 'Each position has its own budget and exit target.'],
  ['Watch for a recovery', 'Scheduled checks look for a qualifying BTC/NGN pullback and recovery.'],
  ['Simulate qualifying buys', 'The engine checks buying permission, available capital, and executable ask depth.'],
  ['Track exits and outcomes', 'Eligible exits use executable bids. Completed trades record fees and realized results.'],
]

const features = [
  ['◉', 'Automated market monitoring', 'Scheduled checks use Quidax BTC/NGN market depth.'],
  ['▦', 'Five independent positions', 'Track each entry, committed capital, and exit target separately.'],
  ['◎', 'Custom sell targets', 'Set a target for an open position or restore its original target.'],
  ['▤', 'Capital allocation', 'Define the maximum amount the engine is authorized to commit.'],
  ['⇄', 'Independent controls', 'Start or stop buying and selling independently.'],
  ['▥', 'Transparent reporting', 'Review completed trades, fees, and realized net profit.'],
  ['◇', 'Paper trading', 'Observe and evaluate the strategy with simulated orders.'],
]

const insights = [
  ['Supply', 'Limited issuance', 'Bitcoin’s issuance schedule approaches a supply cap of 21 million coins. Scarcity alone does not determine price.'],
  ['Access', 'Global network', 'Bitcoin can be transferred across borders. Local rules and exchange access vary.'],
  ['Liquidity', 'Order-book depth', 'The spread and available volume at each price affect what can execute. Liquidity varies by venue and trading pair.'],
  ['Volatility', 'Rapid price changes', 'Prices can move sharply in either direction between scheduled observations.'],
  ['Cycles', 'Changing conditions', 'Rallies, drawdowns, and quieter periods can occur. Past cycles provide context for studying markets.'],
  ['Portfolio', 'Diversification trade-offs', 'Some investors consider Bitcoin for a different source of exposure. Correlations can change, and Bitcoin can increase portfolio volatility and losses.'],
]

function SignIn({ children = 'Sign in with Google' }: { children?: string }) {
  return <a className="landing-action" href="/api/auth/google">{children}</a>
}

function DashboardIllustration() {
  return (
    <figure className="landing-illustration">
      <div className="preview-window">
        <div className="preview-heading"><span>BTC/NGN workspace</span><span className="paper-badge">Paper trading</span></div>
        <div className="preview-summary">
          <p>Authorized capital</p><strong>Five independent positions</strong>
        </div>
        <ol className="preview-slots" aria-label="Illustrative position slots">
          {Array.from({ length: 5 }, (_, index) => <li key={index} aria-label={'Position ' + (index + 1)}>{index + 1}</li>)}
        </ol>
        <div className="preview-controls"><span>Buying and selling controls</span><span>Sell targets by position</span></div>
      </div>
      <BitcoinCoin />
      <figcaption>Dashboard illustration</figcaption>
    </figure>
  )
}

export function LandingPage({ checking, error, denied }: { checking: boolean; error: boolean; denied: boolean }) {
  return (
    <div className="landing" id="home">
      <a className="landing-skip" href="#landing-content">Skip to content</a>
      <header className="landing-header">
        <div className="landing-wrap landing-nav">
          <a href="#home"><img src="/brand/logo.svg" width="205" height="40" alt="BTC Auto Trader home" /></a>
          <nav aria-label="Public navigation">
            {sections.map(([id, label]) => <a href={'#' + id} key={id}>{label}</a>)}
            <SignIn>Sign In</SignIn>
          </nav>
        </div>
      </header>
      <main id="landing-content">
        <section className="landing-wrap landing-hero" aria-labelledby="landing-title">
          <div>
            <p className="paper-badge">Paper trading</p>
            <h1 id="landing-title">Your Bitcoin Strategy. <em>Automated with Precision.</em></h1>
            <p className="landing-lead">Monitor BTC markets, control your trading capital, and automate strategy-based buying and selling from one powerful dashboard.</p>
            <div className="landing-actions"><SignIn /><a className="landing-secondary" href="#how-it-works">Explore How It Works</a></div>
            {denied || error || checking ? <p className="landing-auth-note" role={denied || error ? 'alert' : 'status'}>
              {denied ? 'Sign-in was denied. Use the authorized Google account.' : error ? 'The dashboard is temporarily unavailable.' : 'Checking your session…'}
            </p> : null}
          </div>
          <DashboardIllustration />
        </section>
        <section className="landing-band" id="how-it-works">
          <div className="landing-wrap landing-section">
            <h2>How BTC Auto Trader Works</h2>
            <p className="section-intro">The engine checks conditions before simulating a buy or a sale. A check can pass without placing an order.</p>
            <ol className="workflow-grid">{steps.map(([title, body], index) => (
              <li key={title}><span className="step-number" aria-hidden="true">{index + 1}</span><h3>{title}</h3><p>{body}</p></li>
            ))}</ol>
          </div>
        </section>
        <section className="landing-wrap landing-section" id="features">
          <h2>Why Use BTC Auto Trader?</h2>
          <ul className="feature-grid">{features.map(([icon, title, body]) => <li key={title}>
            <span className="feature-icon" aria-hidden="true">{icon}</span><h3>{title}</h3><p>{body}</p>
          </li>)}</ul>
        </section>
        <section className="insights-band" id="insights">
          <div className="landing-wrap landing-section">
            <p className="eyebrow">Educational indicators</p>
            <h2>Bitcoin Market Insights</h2>
            <p className="section-intro">Six concepts for understanding Bitcoin’s market and its risks.</p>
            <dl className="insight-grid">{insights.map(([category, title, body]) => <div key={category}>
              <span className="insight-label">{category}</span><dt>{title}</dt><dd>{body}</dd>
            </div>)}</dl>
            <p className="insight-sources"><a href="https://bitcoin.org/en/faq">Bitcoin FAQ</a> · <a href="https://www.investor.gov/introduction-investing/investing-basics/investment-products/crypto-asset-related-investments">Investor.gov crypto asset risks</a></p>
          </div>
        </section>
        <section className="landing-wrap landing-section landing-split" id="capital">
          <div><h2>Trading Capital and User Control</h2>
            <p>You choose the amount authorized for automated trading. The limit is separate from your total exchange balance. Raising it does not add funds to the paper account or exchange wallet.</p>
          </div>
          <div className="allocation-example">
            <p className="eyebrow">Illustrative allocation</p>
            <dl><div><dt>Authorized capital</dt><dd>₦100,000</dd></div>
              <div><dt>Independent positions</dt><dd>5</dd></div>
              <div><dt>Allocation per position</dt><dd>₦20,000</dd></div></dl>
          </div>
        </section>
        <section className="landing-band" id="security">
          <div className="landing-wrap landing-section landing-split">
            <div><h2>Exchange Custody and Security</h2><p>Intended live-trading architecture</p></div>
            <div>
              <p>Your assets remain in your exchange account. BTC Auto Trader is designed to automate authorized trading instructions without requiring you to deposit funds into a separate bot-controlled wallet.</p>
              <p><strong>Available today in paper mode.</strong> Orders are simulated, and the dashboard is restricted to the authorized Google account.</p>
            </div>
          </div>
        </section>
        <section className="landing-wrap closing" aria-labelledby="closing-title">
          <div><h2 id="closing-title">Take Control of Your Bitcoin Trading Workflow</h2>
            <p>Start exploring automated trading with clear controls, transparent reporting, and a strategy you can monitor.</p></div>
          <SignIn />
        </section>
      </main>
      <footer className="landing-footer">
        <div className="landing-wrap">
          <div className="footer-top"><a href="#home"><img src="/brand/logo.svg" width="205" height="40" alt="BTC Auto Trader home" /></a><span className="paper-badge">Paper trading</span></div>
          <nav aria-label="Footer navigation">{sections.map(([id, label]) => <a href={'#' + id} key={id}>{label}</a>)}<a href="/api/auth/google">Sign In</a></nav>
          <div className="risk-disclosure"><h2>Risk disclosure</h2>
            <p>BTC Auto Trader is a trading automation tool, not a financial adviser. Cryptocurrency trading involves substantial risk, including loss of capital. Returns are not guaranteed. Users remain responsible for their trading decisions. Assets held on third-party exchanges remain subject to exchange, custody, security, and market risks.</p></div>
          <p className="copyright">© {new Date().getFullYear()} BTC Auto Trader</p>
        </div>
      </footer>
    </div>
  )
}
