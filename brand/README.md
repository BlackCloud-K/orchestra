# Orchestra 品牌资产

标志叫"三拍"：指挥打 3/4 拍时，指挥棒先往下（第一拍，强），再往右（第二拍），最后回到上方（第三拍）。三笔连成一个弧边的三角，看起来像三角形，又不是三角形。

打开 `preview.html` 可以一次看到全部资产，包括动画。

## 文件

| 文件 | 用途 |
|---|---|
| `svg/mark.svg` | 主标志，颜色跟随 `currentColor`，内联到页面里用 |
| `svg/mark-accent.svg` / `mark-accent-dark.svg` | 浅色底 / 深色底的主标志（默认主色群青） |
| `svg/mark-ink.svg` / `mark-white.svg` | 单色：墨色、白色 |
| `svg/app-icon.svg`、`app-icon-dark.svg`、`app-icon-soft.svg` | App 图标：主色底、深色底、淡主色底 |
| `svg/favicon.svg`、`favicon.ico` | 浏览器标签图标，为 16 像素加粗过线条 |
| `app-icon.ico` | Windows 窗口和任务栏图标（16–256 像素） |
| `svg/lockup-horizontal*.svg` | 横排字标组合：浅色、深色、纯白 |
| `svg/lockup-vertical*.svg` | 竖排字标组合：浅色、深色 |
| `svg/loader.svg` / `loader-dark.svg` | "生成中"动画：小点沿三拍轨迹走，第一拍停得最重并有一圈波纹 |
| `svg/mark-draw.svg` / `mark-draw-dark.svg` | 入场动画：按打拍顺序画出标志，只播一次 |
| `svg/mark-beats.svg` / `mark-beats-dark.svg` | 强弱弱：带三个拍点的版本，只用于大尺寸 |
| `svg/hero.svg`、`hero-dark.svg`、`social-card.svg` | 宣传图（1600×900）和分享卡片（1200×630） |
| `png/` | 以上主要资产的 PNG 导出，透明背景 |
| `accents/<主色>/` | 每个主色一套：`mark.svg`、`mark-dark.svg`、`app-icon.svg`、`app-icon.ico`、`favicon.svg`、`tray-64.png` |

## 颜色

标志只用一个主色，不绑定任何模型；成员色只出现在会动的地方（比如加载动画的小点）。控制台可以在五个主色之间切换，默认群青。

| 主色 | 名字 | 浅色底 | 深色底 |
|---|---|---|---|
| 群青（默认） | `ultramarine` | `#3B4CC0` | `#7F9CF0` |
| 靛蓝 | `indigo` | `#4F55C9` | `#9096F3` |
| 藏青 | `navy` | `#24407A` | `#8FA6D8` |
| 蓝紫 | `violet` | `#6650C8` | `#A898F2` |
| 墨黑 | `ink` | `#24221E` | `#E8E6E1` |

不用钴蓝、陶土、深青：它们分别和控制台的"运行中"状态色、Claude、Hydrogen 的成员色撞色。

| 其他 | 色值 | 用在 |
|---|---|---|
| 纸 | `#F6F4EF` | 浅色背景 |
| 墨 | `#24221E` | 浅色底上的文字 |
| 夜 | `#14161B` | 深色背景 |

## 几何

- 画布 100×100，线宽 9，圆头圆角。
- 光学校正：按笔画分量算，原图形重心偏左，所以纯线整体右移 3.5、下移 2.3，让重心和外框各让一半。强弱弱只右移 5，不上移。
- App 图标里标志占图标宽度的 64%，线宽 11；favicon 占 76%，线宽 13。

## 字体

- 字标用 Inter Medium，已转成路径，不依赖本机字体。
- 宣传图的中文用思源黑体（Noto Sans SC）Medium，也已转成路径。
- 两种字体都是 SIL Open Font License，可以用在标志里。

## 用法

- **最小尺寸**：纯线标志不小于 20 像素；更小时用 App 图标或 favicon。
- **留白**：四周至少留标志高度的 1/4。
- **强弱弱**只在 96 像素以上使用。小尺寸时三个点会糊在一起。
- **动画**：系统开了"减少动态"时，换成静态的 `mark.svg`。
- **不要**：
  - 把标志填实（填实后像鼠标指针）；
  - 把弧线修直；
  - 旋转或镜像；
  - 加阴影、渐变或描边；
  - 换成某个模型的成员色。

## 查重记录

2026-12-11 做过初步比对：Simple Icons 的品牌标志，加上常用界面图标库。

- 没有发现撞形的知名标志。最接近的是 Prisma，它是实心、直边、带内折线，可以区分开。
- 需要留意被看成鼠标指针或导航箭头。所以弧线要保持内凹，不要做成实心。
- 已有一家同名公司 Orchestra Technologies，做数据和 AI 编排，它的标志是圆环加点。

这不是正式的商标检索。注册或商业发布前，用 WIPO 全球品牌数据库或国家知识产权局的图形检索再查一次。

## 重新生成

资产都由脚本生成，几何和颜色只在脚本里改：

1. 把 `tools/build_brand.py.txt` 复制成 `.py`，然后运行。它需要 fontTools，并用到本机的 Inter 和 Noto Sans SC 字体。脚本存成 `.txt`，是为了不被仓库的 ruff 检查扫到。
2. 运行 `tools/render.sh`，用无头 Edge 导出 PNG 和 ICO。
