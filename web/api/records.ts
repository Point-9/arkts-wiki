/** Runtime helpers for the deliberately open-ended JSON response objects. */

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function asRecord(
  value: unknown,
  label = "API response",
): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new TypeError(`${label} must be a JSON object`);
  }

  return value;
}

export function readString(
  record: Record<string, unknown>,
  key: string,
): string | undefined {
  const value = record[key];
  return typeof value === "string" ? value : undefined;
}

export function readNullableString(
  record: Record<string, unknown>,
  key: string,
): string | null | undefined {
  const value = record[key];
  return value === null || typeof value === "string" ? value : undefined;
}

export function readNumber(
  record: Record<string, unknown>,
  key: string,
): number | undefined {
  const value = record[key];
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

export function readNullableNumber(
  record: Record<string, unknown>,
  key: string,
): number | null | undefined {
  const value = record[key];
  return value === null ||
    (typeof value === "number" && Number.isFinite(value))
    ? value
    : undefined;
}

export function readBoolean(
  record: Record<string, unknown>,
  key: string,
): boolean | undefined {
  const value = record[key];
  return typeof value === "boolean" ? value : undefined;
}

export function readNullableBoolean(
  record: Record<string, unknown>,
  key: string,
): boolean | null | undefined {
  const value = record[key];
  return value === null || typeof value === "boolean" ? value : undefined;
}

export function readArray(
  record: Record<string, unknown>,
  key: string,
): unknown[] | undefined;
export function readArray<T>(
  record: Record<string, unknown>,
  key: string,
  guard: (value: unknown) => value is T,
): T[] | undefined;
export function readArray<T>(
  record: Record<string, unknown>,
  key: string,
  guard?: (value: unknown) => value is T,
): unknown[] | T[] | undefined {
  const value = record[key];
  if (!Array.isArray(value)) {
    return undefined;
  }
  if (guard && !value.every(guard)) {
    return undefined;
  }

  return value;
}

export function readRecord(
  record: Record<string, unknown>,
  key: string,
): Record<string, unknown> | undefined {
  const value = record[key];
  return isRecord(value) ? value : undefined;
}

export function readRecords(
  record: Record<string, unknown>,
  key: string,
): Record<string, unknown>[] | undefined {
  return readArray(record, key, isRecord);
}
