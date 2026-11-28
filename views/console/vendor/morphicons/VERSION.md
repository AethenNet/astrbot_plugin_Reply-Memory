# morphicons（控制台图标/Morph 动画素材）

- 来源：项目内自带的 vendor 资源（上游参考 morphicons 动画思路，代码为本项目内联实现）。
- 版本：自 r70（UI104）起由构建脚本合并压缩为单文件 `dom.js`；不再包含 `region.js` 等分块。
- 许可：MIT（见同目录 `LICENSE`）。
- 校验：构建后通过 `node --check`、Playwright 图标形变用例与 40 张主截图回归；
  发布包内不含 sourcemap，控制台源码分片在仓库 `views/console/js/`。

> 若未来升级上游资源，请在此记录上游仓库、commit 与文件 SHA-256。
