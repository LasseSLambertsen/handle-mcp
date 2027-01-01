# 0028: Lidl is search, offers, receipts and the Lidl Plus list as cart

## The problem

Lidl is the fifth store. Denmark has no Lidl grocery webshop, no documented
product API and no developer portal. The shop's own search endpoint
(`/q/api/search`) answers 401 to handle-mcp's honest User-Agent, and ADR 0021
forbids dressing up as the app to get past that. Pretending Lidl is a full
store would break compare_basket: its published assortment is weekly offers
and selected permanent lines, not the whole shelf.

## The decision

- Phase 1, search and offers, no login: lidl.dk's public search page is
  server-rendered, and every product tile carries its product JSON in a
  `data-grid-data` attribute (price, unit price, packaging, Lidl Plus price,
  offer dates). One request per call reads that page. A Lidl Plus price wins
  over the shelf price, which becomes `before_price`, because the human has
  Lidl Plus. Offers are the on-offer tiles from one rendered page of the
  published assortment: a first look, not the whole leaflet.
- The limits are said, not hidden: only the first rendered page (up to 48
  tiles), only the published assortment, national prices. The human's store
  is Aabybro (Vestergade 2), a small store that does not carry every line, so
  `terms` and `delivery_info` name it and say a product here is not a promise
  it is on that shelf.
- Phase 3, the cart is the Lidl Plus shopping list, on the human's word
  (2027-01-01): an APK read found shopping-list.lidlplus.com, verified live
  on the human's account. GET api/v4/lists?country=DK, POST creates a list,
  GET .../lists/{id}/items reads lines, PATCH .../lists/{id} upserts lines
  (Country and Store-Id headers; a line is free text {id, title, isChecked,
  quantity, type: 1, lastUpdate}, and an update without a fresh lastUpdate
  is silently ignored). The first Standard list is the cart; quantity 0
  ticks a line off, as no single-line delete is verified. DELETE on a list
  deletes the whole list and is never used. Coupons are never activated:
  that is a write on the account.
- Phase 2, receipts, prepared but not yet proven live: login is OAuth2
  authorization code with PKCE on Lidl's own page
  (`handle-mcp login lidl --app`, Country=DK, language=da-DK). Lidl only
  accepts the app's redirect URI (`com.lidlplus.app://callback`), so the
  human pastes that callback address, or only its `code=` part, back into
  the terminal. The password is typed only on Lidl's page, never in a chat
  and never here; reCAPTCHA and any SMS code are the human's to solve, never
  bypassed. Only tokens are saved (ADR 0003), on the human's own machine.
  Refresh tokens rotate: a refresh is one call, never retried, and the new
  token is saved at once.
- Receipts are read only: `orders` lists tickets
  (`GET tickets.lidlplus.com/api/v2/DK/tickets`), `order` reads one
  (`GET .../api/v3/DK/tickets/{id}`). Parsing accepts the shapes community
  clients document (JSON `itemsLine`, or the HTML printed receipt's
  data-art-* spans) until a real Danish receipt proves which one DK sends.
- Calls are few and sequential, no polling, and every call carries
  handle-mcp's own User-Agent (ADR 0021). The app headers the tickets
  backend requires are protocol, not a disguise.

## Why

- The public page is the one Lidl surface that answers honestly without a
  login or a costume. Reading it keeps the security boundary the human set:
  nothing is bypassed, no other account is touched.
- Honest terms keep compare_basket fair: Lidl's total is goods only at
  national prices for the published assortment, and missing items stay
  missing rather than guessed.

## Proven live

On 1 January 2027, without a login: `GET https://www.lidl.dk/q/search?q=mælk`
answered 200 with product tiles whose JSON carried Lidl Plus prices
(MILBONA langtidsholdbar mælk 10,00 kr, before 11,95 kr, 02.01.–09.01.),
and an empty search rendered 48 tiles. `/q/api/search` answered 401 to the
honest User-Agent and is not used.

## Not proven live

The phase 2 login and Danish receipts: no Lidl Plus login has been performed
through handle-mcp yet, and the DK receipt shape is unverified. The login
flow, token rotation and both documented receipt shapes are unit-tested
offline. First live step is the human running `handle-mcp login lidl --app`
on their own machine; tokens stay there.
