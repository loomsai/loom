/** Dollars to the 6 places cost and budgets are kept to, so a spend just past its budget
 * never reads as at it: "$2.50", "$1.000004". */
export function usd(amount: number): string {
  const text = amount.toLocaleString("en-US", { minimumFractionDigits: 6, maximumFractionDigits: 6 });
  return `$${text.replace(/0{1,4}$/, "")}`;
}
