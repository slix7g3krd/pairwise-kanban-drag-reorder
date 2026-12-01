# pairwise-kanban-drag-reorder

## 领域

应用开发

## 主题

看板拖拽落点与协作排序

## 说明

落点按元素命中、提交按元素位置、撤销按操作归属。

## 目录

- `web/__init__.py`
- `web/kanban.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_kanban.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
