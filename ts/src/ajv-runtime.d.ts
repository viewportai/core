export interface AjvError {
  instancePath: string;
  schemaPath: string;
  keyword: string;
  params: Record<string, unknown>;
}
/** The shape of an ajv standalone validate function. */
export interface AjvValidateFunction {
  (data: unknown): boolean;
  errors?: AjvError[] | null;
}
export declare const ucs2length: (s: string) => number;
export declare const equal: (a: unknown, b: unknown) => boolean;
