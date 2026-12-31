// FastAPI validation errors can include the full submitted form. Show only known field hints.
const messages = new Map([
  ['coefficient', '定价系数要填大于 0 的数字，最多 6 位小数，例如 0.62'],
  ['markup', '固定加价请填金额，最多 2 位小数，例如 3'],
  ['reserve', '预留运费请填非负金额，最多 2 位小数，不预留填 0'],
  ['discountZhe', '商品折扣请填大于 0、不超过 10 的折数，例如七折填 7，不打折留空'],
  ['targetFormula', '请检查成交价公式，使用显示的字段名和四则运算'],
  ['listingFormula', '请检查上架标价公式，使用显示的字段名和四则运算'],
  ['goodsCost', '试算货款请填非负金额，最多 2 位小数'],
  ['shipping', '试算实际运费请填非负金额，包邮填 0，最多 2 位小数'],
  ['shops', '店铺信息已变化，请刷新列表后重新选择店铺'],
])

function hint(issue: unknown, rows: number[]): string {
  if (!issue || typeof issue !== 'object' || !('loc' in issue) || !Array.isArray(issue.loc)) return ''
  const path = issue.loc.filter(part => part !== 'body' && part !== 'terms')
  if (path[0] === 'offers' && typeof path[1] === 'number') {
    const field = path[2] === 'type' ? '优惠类型（1 至 80 字）' : '优惠内容（1 至 500 字）'
    const row = rows[path[1]] ?? path[1]
    return '请填写第 ' + (row + 1) + ' 行' + field + '，不用这行可以删除'
  }
  if (path.length) return messages.get(path[0]) ?? ''
  if ('msg' in issue && typeof issue.msg === 'string') {
    if (issue.msg.includes('商品折扣')) return '商品折扣只填在上方的「商品折扣」栏，请删除下方重复的商品折扣行'
    if (issue.msg.includes('公式')) return '请展开定价公式，检查字段名、括号和运算符'
  }
  return ''
}

export function pricingMessage(issues: unknown[], rows: number[]): string {
  return [...new Set(issues.map(issue => hint(issue, rows)).filter(Boolean))].join('。') || '请检查本店定价和优惠的填写格式'
}
