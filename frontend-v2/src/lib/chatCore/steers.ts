/**
 * What the agent's program reads in a message as more than words: a command
 * (also with blanks before it), a skill anywhere, a file it reads along
 * (`@name`), a model it is to ask (`^name`). It does that only at the
 * beginning of a turn, so such a message waits for one instead of steering.
 *
 * The chat's daemon decides (`steers_as_words` in `docker/omp-bridge/acp_chat.py`);
 * this says it before the message is sent. One list of examples tests both.
 */
const MORE_THAN_WORDS = /^\s*\/|(?:^|\s)(?:\/skill:|\^)\S|(?:^|[\s([{<"'`])@[^\s@]/;

export const steersAsWords = (text: string): boolean => !MORE_THAN_WORDS.test(text);
