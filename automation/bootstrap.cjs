const fs = require('node:fs');
const path = require('node:path');

const [directory] = process.argv.slice(2);
const token = process.env.VIP_JOB_TOKEN;
if (!token) throw new Error('VIP_JOB_TOKEN is missing');
const credential = {
  id: 'DonatelloVipAuth',
  name: 'Donatello VIP Job Token',
  type: 'httpHeaderAuth',
  data: { name: 'X-Job-Token', value: token },
};
const workflow = JSON.parse(fs.readFileSync('/opt/footy/n8n-workflow.json', 'utf8'));
workflow.id = 'DonatelloVipJobs';
for (const node of workflow.nodes) {
  if (node.type !== 'n8n-nodes-base.httpRequest') continue;
  node.credentials = { httpHeaderAuth: { id: credential.id, name: credential.name } };
}
for (const [file, value] of [['credentials.json', [credential]], ['workflow.json', [workflow]]]) {
  fs.writeFileSync(path.join(directory, file), JSON.stringify(value), { mode: 0o600 });
}
