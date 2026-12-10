# Changelog

## [2.0.0](https://github.com/andrewtryder/ha-ebay/compare/v1.3.0...v2.0.0) (2026-12-10)


### ⚠ BREAKING CHANGES

* Home Assistant 2026.11.0 or newer is required. Existing installations retain legacy compatibility without forced reauthorization. Restoring a pre-upgrade Home Assistant backup is the supported rollback procedure following modern authorization.

### Features

* modernize eBay integration with read-only GraphQL and REST APIs ([b492eed](https://github.com/andrewtryder/ha-ebay/commit/b492eedc4565af2074e33c888738e19b66d5b3fb))

## [1.3.0](https://github.com/andrewtryder/ha-ebay/compare/v1.2.1...v1.3.0) (2026-11-30)


### Features

* add modern eBay read adapters for XML migration ([#135](https://github.com/andrewtryder/ha-ebay/issues/135)) ([ae1b2b5](https://github.com/andrewtryder/ha-ebay/commit/ae1b2b59b19dd2f4c27a130a16a27e0afc7fdaa6))

## [1.2.1](https://github.com/andrewtryder/ha-ebay/compare/v1.2.0...v1.2.1) (2026-11-30)


### Bug Fixes

* harden API response validation and diagnostic privacy ([#132](https://github.com/andrewtryder/ha-ebay/issues/132)) ([509b553](https://github.com/andrewtryder/ha-ebay/commit/509b553b630857385039f5704c61598efc09065e))

## [1.2.0](https://github.com/andrewtryder/ha-ebay/compare/v1.1.3...v1.2.0) (2026-11-29)


### Features

* **blueprints:** add bid-ending and sale notifications ([#133](https://github.com/andrewtryder/ha-ebay/issues/133)) ([8061ee2](https://github.com/andrewtryder/ha-ebay/commit/8061ee2f5158e20d25078fc889931d6e3f6e7d9f))

## [1.1.3](https://github.com/andrewtryder/ha-ebay/compare/v1.1.2...v1.1.3) (2026-11-29)


### Bug Fixes

* **auth:** improve privacy-safe reauthentication and OAuth logging ([#130](https://github.com/andrewtryder/ha-ebay/issues/130)) ([7c9c740](https://github.com/andrewtryder/ha-ebay/commit/7c9c740f77794d0bce25b1838ca96c8a71e6a307))

## [1.1.2](https://github.com/andrewtryder/ha-ebay/compare/v1.1.1...v1.1.2) (2026-11-27)


### Bug Fixes

* **diagnostics:** read integration version via async_get_integration ([#128](https://github.com/andrewtryder/ha-ebay/issues/128)) ([8e3b753](https://github.com/andrewtryder/ha-ebay/commit/8e3b7536cbea322bc40b0fa1d87ae69b71c74b77))

## [1.1.1](https://github.com/andrewtryder/ha-ebay/compare/v1.1.0...v1.1.1) (2026-11-05)


### Bug Fixes

* **deps:** synchronize project metadata version with release version ([#117](https://github.com/andrewtryder/ha-ebay/issues/117)) ([6feae50](https://github.com/andrewtryder/ha-ebay/commit/6feae5046a4525c13149b5899f3219280f98ec1e))

## [1.1.0](https://github.com/andrewtryder/ha-ebay/compare/v1.0.2...v1.1.0) (2026-11-03)


### Features

* **sensor:** disable per-item sensors by default and add item summary attributes ([#115](https://github.com/andrewtryder/ha-ebay/issues/115)) ([482b3e3](https://github.com/andrewtryder/ha-ebay/commit/482b3e323edbb8a6423ed35bd79324f48379722a))

## [1.0.2](https://github.com/andrewtryder/ha-ebay/compare/v1.0.1...v1.0.2) (2026-11-03)


### Bug Fixes

* accept real GetUser responses during account identity verification ([#113](https://github.com/andrewtryder/ha-ebay/issues/113)) ([c8343ab](https://github.com/andrewtryder/ha-ebay/commit/c8343abf970f8923af3a83501de9d86826dcae0f))

## [1.0.1](https://github.com/andrewtryder/ha-ebay/compare/v1.0.0...v1.0.1) (2026-11-03)


### Bug Fixes

* repair Home Assistant onboarding translations and setup UX ([#110](https://github.com/andrewtryder/ha-ebay/issues/110)) ([58f8cc0](https://github.com/andrewtryder/ha-ebay/commit/58f8cc09c446e4a03484bf9f7a2ce1526abbffcd))

## [1.0.0](https://github.com/andrewtryder/ha-ebay/compare/v0.9.0...v1.0.0) (2026-11-02)


### ⚠ BREAKING CHANGES

* Consolidate eBay integration architecture, prune dead exploratory scaffolding, streamline storage and clients into unified modules, and establish the v1.0.0 production baseline.

### Features

* consolidate codebase and finalize v1.0.0 architecture ([#108](https://github.com/andrewtryder/ha-ebay/issues/108)) ([0aa04a7](https://github.com/andrewtryder/ha-ebay/commit/0aa04a79c126640fed477ff0fbc498c139033dd1))

## [0.9.0](https://github.com/andrewtryder/ha-ebay/compare/v0.8.3...v0.9.0) (2026-11-01)


### Features

* add read-only eBay GraphQL transport ([#94](https://github.com/andrewtryder/ha-ebay/issues/94)) ([60f656f](https://github.com/andrewtryder/ha-ebay/commit/60f656fb3bf1c40ca3e445820b704cee585115d0))
* audit and validate remaining legacy eBay API dependencies ([#102](https://github.com/andrewtryder/ha-ebay/issues/102)) ([e34298f](https://github.com/andrewtryder/ha-ebay/commit/e34298f1b11ced92b6f94a5a4d6f8e79c9cfd803))
* establish safe multi-account identity and config entry isolation ([#103](https://github.com/andrewtryder/ha-ebay/issues/103)) ([ee7b769](https://github.com/andrewtryder/ha-ebay/commit/ee7b769fa84113b5d5189ae4168cffd729821ed4))
* **graphql:** add opt-in Watchlist XML vs GraphQL parity test harness ([#95](https://github.com/andrewtryder/ha-ebay/issues/95)) ([14ce43f](https://github.com/andrewtryder/ha-ebay/commit/14ce43f3a4997a77aef43eba080f869d6056ebb4))
* **graphql:** add read-only Active Seller Listings contract and parity validation harness ([#98](https://github.com/andrewtryder/ha-ebay/issues/98)) ([4ac5c80](https://github.com/andrewtryder/ha-ebay/commit/4ac5c808b21c232b90f982e3f215f1ac301fa264))
* **graphql:** prepare read-only Auction API contract and bidding parity validation ([#97](https://github.com/andrewtryder/ha-ebay/issues/97)) ([4c2f394](https://github.com/andrewtryder/ha-ebay/commit/4c2f39424527866f05062f79882087f7a165394b))
* harden eBay polling reliability and quota handling ([#106](https://github.com/andrewtryder/ha-ebay/issues/106)) ([2fa1985](https://github.com/andrewtryder/ha-ebay/commit/2fa1985ececcac07e42a9bc3afb627bbef87b741))
* simplify eBay OAuth onboarding in Home Assistant ([43c5041](https://github.com/andrewtryder/ha-ebay/commit/43c5041d6598199000837f14a9df30e41e15e0b9))
* simplify eBay OAuth onboarding in Home Assistant ([501cda4](https://github.com/andrewtryder/ha-ebay/commit/501cda4792379b47155987bd22656660d93d965a))
* simplify eBay OAuth setup with guided onboarding ([#105](https://github.com/andrewtryder/ha-ebay/issues/105)) ([49ad7f8](https://github.com/andrewtryder/ha-ebay/commit/49ad7f8f4114e449066f6d17caf5d2e4e482135b))
* validate modern eBay offers and negotiation history ([#100](https://github.com/andrewtryder/ha-ebay/issues/100)) ([4fb48dd](https://github.com/andrewtryder/ha-ebay/commit/4fb48ddbb8bb95e8652ad813d5ac506105c0b6f4))
* validate modern eBay sold and unsold listing classification ([#101](https://github.com/andrewtryder/ha-ebay/issues/101)) ([823dce0](https://github.com/andrewtryder/ha-ebay/commit/823dce063dbd2dde77fb39cdbf9d03a2e7cc41a3))


### Bug Fixes

* **oauth:** address PR [#92](https://github.com/andrewtryder/ha-ebay/issues/92) review feedback on reauth reloads and failure handling ([2d85b41](https://github.com/andrewtryder/ha-ebay/commit/2d85b41e193954dbee1745fd70765e1da229f78f))

## [0.8.3](https://github.com/andrewtryder/ha-ebay/compare/v0.8.2...v0.8.3) (2026-10-01)


### Bug Fixes

* format imports and set executable mode on brand assets script ([5ae9ce0](https://github.com/andrewtryder/ha-ebay/commit/5ae9ce062e3a0afe1993f937147ffa9156b4aeeb))

## [0.8.2](https://github.com/andrewtryder/ha-ebay/compare/v0.8.1...v0.8.2) (2026-07-29)


### Bug Fixes

* pin ruff to the version pre-commit enforces ([0b1d18d](https://github.com/andrewtryder/ha-ebay/commit/0b1d18d5b586bfb660eeb95fe0f18c236822dc4d))
* pin ruff to the version pre-commit enforces ([9904159](https://github.com/andrewtryder/ha-ebay/commit/99041598748f118b5914d537440729063ca04948))

## [0.8.1](https://github.com/andrewtryder/ha-ebay/compare/v0.8.0...v0.8.1) (2026-07-29)


### Bug Fixes

* route Analytics through shared REST soft-fail handling ([91a1650](https://github.com/andrewtryder/ha-ebay/commit/91a1650ef6ef2dda058dde33ff027ef59f07220a))
* route Analytics through shared REST soft-fail handling ([ec776ad](https://github.com/andrewtryder/ha-ebay/commit/ec776adb73aa4c0a04361f74bb3bd58e04fb35b1))

## [0.8.0](https://github.com/andrewtryder/ha-ebay/compare/v0.7.0...v0.8.0) (2026-07-19)


### Features

* expand finances payout and funds monitoring ([#70](https://github.com/andrewtryder/ha-ebay/issues/70)) ([67097f4](https://github.com/andrewtryder/ha-ebay/commit/67097f48238c030625cef2ac3b903fe57bb3c313))
* expose account privilege used listing limits ([#69](https://github.com/andrewtryder/ha-ebay/issues/69)) ([99d8b22](https://github.com/andrewtryder/ha-ebay/commit/99d8b22dd38b0c3c182a38a6d480d2714ccd7793))
* structured pin and price-target options UI ([#72](https://github.com/andrewtryder/ha-ebay/issues/72)) ([11c6d7a](https://github.com/andrewtryder/ha-ebay/commit/11c6d7a85fdd2c862eac314721f232f83345a664))

## [0.7.0](https://github.com/andrewtryder/ha-ebay/compare/v0.6.4...v0.7.0) (2026-07-19)


### Features

* persist ending-soon keys and ID-based feedback events ([#64](https://github.com/andrewtryder/ha-ebay/issues/64)) ([d3abc8a](https://github.com/andrewtryder/ha-ebay/commit/d3abc8afb9241e30b8cd2016df0791a328be1906))
* structured API failures, REST status, and marketplace gates ([#60](https://github.com/andrewtryder/ha-ebay/issues/60)) ([5e934eb](https://github.com/andrewtryder/ha-ebay/commit/5e934eb658591305340730045661073521ba2251))
* transactional reauth, entity grace, and seller UI polish ([#66](https://github.com/andrewtryder/ha-ebay/issues/66)) ([97bbcc4](https://github.com/andrewtryder/ha-ebay/commit/97bbcc473aa8f583cf668295744bfb1789ab29d1))

## [0.6.4](https://github.com/andrewtryder/ha-ebay/compare/v0.6.3...v0.6.4) (2026-07-18)


### Bug Fixes

* resolve Feedback username via Trading GetUser ([a57265d](https://github.com/andrewtryder/ha-ebay/commit/a57265d62ec12406a81610077c0d012ed130da10))
* resolve Feedback username via Trading GetUser ([941d864](https://github.com/andrewtryder/ha-ebay/commit/941d864e4cfdb81c8c908554bed55a3581e9c63a))

## [0.6.3](https://github.com/andrewtryder/ha-ebay/compare/v0.6.2...v0.6.3) (2026-07-15)


### Bug Fixes

* send Feedback API user_id and parse rating summary ([a8ea0c4](https://github.com/andrewtryder/ha-ebay/commit/a8ea0c4b4014fdc2f1a36629bbf7200eab082bad))
* send Feedback API user_id and parse rating summary ([aa34900](https://github.com/andrewtryder/ha-ebay/commit/aa3490008f2854e927010228dd71e3928bfd4187))

## [0.6.2](https://github.com/andrewtryder/ha-ebay/compare/v0.6.1...v0.6.2) (2026-07-14)


### Bug Fixes

* clear repairs when optional features are disabled ([6152c55](https://github.com/andrewtryder/ha-ebay/commit/6152c55557c918ad12783538f5b52746167ef66b))
* persist repair streaks and analytics missing-scope detection ([6595bd4](https://github.com/andrewtryder/ha-ebay/commit/6595bd4572e367b9ed7d8dfd8a38226941141ff9))
* persist repair streaks and detect analytics missing scope at runtime ([6222a76](https://github.com/andrewtryder/ha-ebay/commit/6222a761f9e1df3fbf770033ef1dd6826a483cbd))
* persist repair streaks and detect analytics missing scope at runtime ([#53](https://github.com/andrewtryder/ha-ebay/issues/53)) ([69a5166](https://github.com/andrewtryder/ha-ebay/commit/69a516665ef528bc101a5007a415abd67f6d4936))

## [0.6.1](https://github.com/andrewtryder/ha-ebay/compare/v0.6.0...v0.6.1) (2026-07-14)


### Bug Fixes

* gate repairs and seller-ops refresh correctness ([#44](https://github.com/andrewtryder/ha-ebay/issues/44)) ([8e78ac5](https://github.com/andrewtryder/ha-ebay/commit/8e78ac598b20b791cd942f4e43ba85ac75de44ca))
* map unknown eBay enums to UNKNOWN ([#45](https://github.com/andrewtryder/ha-ebay/issues/45)) ([b7c6ecb](https://github.com/andrewtryder/ha-ebay/commit/b7c6ecb5971b5acc74ac697b2bc5b6492c9f8a2a))
* require Selling when Analytics is enabled ([#46](https://github.com/andrewtryder/ha-ebay/issues/46)) ([843c4a8](https://github.com/andrewtryder/ha-ebay/commit/843c4a8c17feda3fb0b1ab8b3be282c0fb456e29))

## [0.6.0](https://github.com/andrewtryder/ha-ebay/compare/v0.5.3...v0.6.0) (2026-07-13)


### Features

* add importable notification automation blueprints ([7c44113](https://github.com/andrewtryder/ha-ebay/commit/7c441130c5dd9516179d6ff01d2ae3b17eb1540e))
* add problem binary sensors for seller-ops health ([5cb6861](https://github.com/andrewtryder/ha-ebay/commit/5cb6861e09c4b8b2e5db38f16f72d2cb6fd25bd7))
* add repairs issues and per-section refresh schedules ([3e0c265](https://github.com/andrewtryder/ha-ebay/commit/3e0c265527e55d8e92d476da30dbaebe52d551d4))
* blueprints, repairs, refresh schedules, and options sections ([d2cd4bc](https://github.com/andrewtryder/ha-ebay/commit/d2cd4bc49fbfa63e18582479185b94cf37c5c1bd))
* emit confirmed sold and unsold selling events ([7fe351c](https://github.com/andrewtryder/ha-ebay/commit/7fe351c8c659d67f0561657bc841c04f5297dd8c))
* make OAuth scopes modular and decouple seller-ops fetches ([f9d2580](https://github.com/andrewtryder/ha-ebay/commit/f9d2580267dc01eb7725e3eb3d6fb9d53b8fb89b))
* modular OAuth scopes, seller-ops semantics, and confirmed sold/unsold events ([863d611](https://github.com/andrewtryder/ha-ebay/commit/863d6111a01fbe75800a521b66b4a2d0538da25c))
* organize options flow into menu sections ([af4f633](https://github.com/andrewtryder/ha-ebay/commit/af4f633f1dc3494a04467754eec13d93bf1a3ed2))
* reduce entity clutter and improve seller-ops sensor semantics ([a0ac176](https://github.com/andrewtryder/ha-ebay/commit/a0ac176ce8a931159b8c662aefe30c6f2e51d31d))


### Bug Fixes

* nest repair issue fix-flow strings under step ([ec93aac](https://github.com/andrewtryder/ha-ebay/commit/ec93aac9e31e17f473730be29bee589aa23ed012))

## [0.5.3](https://github.com/andrewtryder/ha-ebay/compare/v0.5.2...v0.5.3) (2026-07-12)


### Bug Fixes

* use Home Assistant calendar entity descriptions ([156308d](https://github.com/andrewtryder/ha-ebay/commit/156308d9a32d0692d0f00083822afd83d0944ac9))
* use Home Assistant calendar entity descriptions ([bd92eed](https://github.com/andrewtryder/ha-ebay/commit/bd92eed6814be90e10d060cbf6c1b0dff0331f7c))

## [0.5.2](https://github.com/andrewtryder/ha-ebay/compare/v0.5.1...v0.5.2) (2026-07-12)


### Bug Fixes

* use valid feedback OAuth scope ([30f6ad0](https://github.com/andrewtryder/ha-ebay/commit/30f6ad0c665f764c78b833fddb35df7b58fe2bce))
* use valid feedback OAuth scope ([4e5187d](https://github.com/andrewtryder/ha-ebay/commit/4e5187dd078a6cbda806c5caa9c2b7c6cf496b72))

## [0.5.1](https://github.com/andrewtryder/ha-ebay/compare/v0.5.0...v0.5.1) (2026-07-12)


### Bug Fixes

* make reauth credentials schema frontend-serializable ([1c2b074](https://github.com/andrewtryder/ha-ebay/commit/1c2b074f9a2daefca009ad129ba618925d4f94d2))
* make reauth credentials schema frontend-serializable ([05c6986](https://github.com/andrewtryder/ha-ebay/commit/05c69865ab85350da1b960b1bd1d70f7903610ed))

## [0.5.0](https://github.com/andrewtryder/ha-ebay/compare/v0.4.1...v0.5.0) (2026-07-12)


### Features

* add read-only seller-ops monitoring and telemetry hardening ([69e2b98](https://github.com/andrewtryder/ha-ebay/commit/69e2b98ce77fcdf3f9a4f03fdc14a9ac78739f6d))
* add read-only seller-ops monitoring and telemetry hardening ([bd54d96](https://github.com/andrewtryder/ha-ebay/commit/bd54d96c632f4624289a5960d394ce0daaa2e84d))

## [0.4.1](https://github.com/andrewtryder/ha-ebay/compare/v0.4.0...v0.4.1) (2026-07-12)


### Bug Fixes

* Add events, calendars, refresh button, and health diagnostics ([c08598e](https://github.com/andrewtryder/ha-ebay/commit/c08598e75bd4c28dd250886b5435d9bb5d1d8888))

## [0.4.0](https://github.com/andrewtryder/ha-ebay/compare/v0.3.5...v0.4.0) (2026-07-11)


### Features

* Add debug visibility for eBay refreshes ([ac23449](https://github.com/andrewtryder/ha-ebay/commit/ac234496808bf3cde2d1fc26938eb13605c1f0fa))

## [0.3.5](https://github.com/andrewtryder/ha-ebay/compare/v0.3.4...v0.3.5) (2026-07-11)


### Bug Fixes

* harden truncated baselines, auth handling, and release CI ([87f88fe](https://github.com/andrewtryder/ha-ebay/commit/87f88fe42e1b66c8e14d31727d8a6dee97e12e41))
* harden truncated baselines, auth handling, and release CI ([d81b5c2](https://github.com/andrewtryder/ha-ebay/commit/d81b5c273819098f2068c7885285b381352d8575))

## [0.3.4](https://github.com/andrewtryder/ha-ebay/compare/v0.3.3...v0.3.4) (2026-07-11)


### Bug Fixes

* ebay telemetry edge cases ([e3c23a3](https://github.com/andrewtryder/ha-ebay/commit/e3c23a332bf6d4b46114053b05b79a0d1c0880eb))
* ending-soon stale timer validation ([c0d20c6](https://github.com/andrewtryder/ha-ebay/commit/c0d20c67b416fa38cdfc9786d201fee3b977a1d3))

## [0.3.3](https://github.com/andrewtryder/ha-ebay/compare/v0.3.2...v0.3.3) (2026-07-11)


### Bug Fixes

* eBay event semantics and optional telemetry ([d205b45](https://github.com/andrewtryder/ha-ebay/commit/d205b458b1835907fcffc6e8fa66588760ba266a))

## [0.3.2](https://github.com/andrewtryder/ha-ebay/compare/v0.3.1...v0.3.2) (2026-07-11)


### Bug Fixes

* align release-please version handling ([dcc0679](https://github.com/andrewtryder/ha-ebay/commit/dcc06793af12bef9f37954ca2ae101374e7ecdc0))
* align release-please version handling ([49ea289](https://github.com/andrewtryder/ha-ebay/commit/49ea289b5170c2952a2637cbd1cb479e9875b3a2))

## [0.3.1](https://github.com/andrewtryder/ha-ebay/compare/v0.3.0...v0.3.1) (2026-07-10)


### Bug Fixes

* classify OAuth token failures and harden ending-soon events ([a79eb3b](https://github.com/andrewtryder/ha-ebay/commit/a79eb3b76ae99dbb78732e8d99655d9abe85659b))

## [0.3.0](https://github.com/andrewtryder/ha-ebay/compare/v0.2.0...v0.3.0) (2026-07-10)


### Features

* guide eBay OAuth setup flow ([508dec2](https://github.com/andrewtryder/ha-ebay/commit/508dec2cb25d16981665493ca75515cf556c3e36))

## [0.2.0](https://github.com/andrewtryder/ha-ebay/compare/v0.1.0...v0.2.0) (2026-07-10)


### Features

* native Home Assistant OAuth for eBay ([bb5bae5](https://github.com/andrewtryder/ha-ebay/commit/bb5bae5139fb96b818a1a9b0a559a1589b437aa7))


### Bug Fixes

* HA devcontainer readiness and pin 2026.3.0 ([451e302](https://github.com/andrewtryder/ha-ebay/commit/451e302d4fab0c4a637fae5ab58c5225d915fcdf))
