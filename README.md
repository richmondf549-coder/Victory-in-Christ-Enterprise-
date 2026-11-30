# Victory in Christ Enterprise - storefront, calculators and owner admin

```
frontend/  index.html (shop)  admin.html (owner)  config.js (API address)
backend/   app.py  requirements.txt  .env.example
```

## 1. Test on the phone (Acode terminal)
```
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ADMIN_PIN=1234 python app.py
```
Open http://localhost:5000 (shop) and http://localhost:5000/admin.html (owner).
The database file `storefront.db` is created and filled with starter products on first run.

## 2. Before going public: replace the placeholder numbers
All starting prices are placeholders. Open admin.html, enter today's real depot prices, tap Save.
Also set in Settings: labour per kg, deposit %, and the delivery zone fees.

## 3. Deploy
- Push the repo to GitHub.
- Render (Web Service): root directory `backend`, build `pip install -r requirements.txt`,
  start `gunicorn app:app`. Add the environment variables from `.env.example`.
- IMPORTANT: Render's free tier erases files on every redeploy/restart, which would erase the
  orders. Attach a persistent disk (paid) and set DB_PATH to it, or move to Postgres.
- Netlify: publish the `frontend` folder. Edit `frontend/config.js` and set
  `window.VCE_API` to your Render address.
- Set FRONTEND_ORIGIN on Render to your Netlify address.

## 4. Paystack MoMo (optional)
Add PAYSTACK_SECRET_KEY on Render. In the Paystack dashboard, set the webhook URL to
`https://YOUR-RENDER-ADDRESS/api/paystack/webhook`. Without the key the shop still works:
customers confirm by WhatsApp and the owner marks deposits as paid in Admin.

## 5. Daily routine for the owner
1. Open /admin.html, enter PIN.
2. Change the rod prices, tap Save (about 30 seconds).
3. Tap "Share price list on WhatsApp" for the Status price card.
4. Orders tab: custom cage jobs cannot move to "Fabricating" until the deposit is marked paid.

## How the maths works (same in the page and on the server)
- Price: Q x bulk price if Q >= bulk minimum, else Q x unit price. The server recalculates
  every order, so a customer cannot change prices from their browser.
- Steel weight: kg per metre = d x d / 162 (d in mm).
- Ring length = 2 x ((width - 50) + (depth - 50)) mm + 0.2 m for hooks (25mm cover each side).
- Rings per cage = floor(height / spacing) + 1. Each main bar = height + 0.3 m.
- Material cost = metres x (rod price / 12). Labour = kg x labour rate.
Have the workshop check these allowances against how the cages are really made, and adjust.
