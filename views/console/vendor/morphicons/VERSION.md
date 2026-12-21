# morphicons（控制台图标/Morph 动画素材）

- 来源：项目内自带的 vendor 资源（上游参考 morphicons 动画思路，代码为本项目内联实现）。
- 结构：`views/console/vendor/morphicons/` 保留 ESM 分块（入口 `dom.js` 及
  `spring-*.js`、`normalize-*.js`、`resample-*.js`、`region-*.js`，兼容别名 `region.js`）；
  自 r87 去构建化起，发布包直接随源码携带上述 ESM 分块（不再打包压缩为单文件），
  运行时动态 import `./vendor/morphicons/dom.js`，导出不变。
- 许可：MIT（见同目录 `LICENSE`）。
- 校验：通过 `node --check`、Playwright 图标形变用例（`tests/e2e/icon-morph.spec.mjs`）
  与 E2E 截图基线回归；发布包内不含 sourcemap，控制台源码分片位于 `views/console/js/`。

> 若未来升级上游资源，请在此记录上游仓库、commit 与文件 SHA-256。
